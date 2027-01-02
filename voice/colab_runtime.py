# -*- coding: utf-8 -*-
"""Cross-platform Colab CLI account wrapper for VirtualLive (Windows/macOS/Linux).

Every Google account lives in its own directory under ``voice/accounts/accountN``
(env ``VL_ACCOUNTS_DIR``) with its OWN HOME/USERPROFILE/APPDATA/LOCALAPPDATA and
XDG_* dirs, so colab-cli keeps its OAuth token (plaintext keyring) and session
state isolated per account.

Usage as a small CLI for debugging:
    python colab_runtime.py which            -> account dirs with tokens + emails
    python colab_runtime.py exec <N> <script.py> [timeout]
    python colab_runtime.py up [--account N] [--voice ID]
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"

HERE = os.path.dirname(os.path.abspath(__file__))
WS = os.path.dirname(HERE)


def _env_path(name: str, default: str) -> str:
    val = (os.environ.get(name) or "").strip()
    return os.path.abspath(os.path.expanduser(val)) if val else default


# Voice library / base models live in the app root (same defaults as vl.paths).
VOICES_DIR = _env_path("VL_VOICES_DIR", _env_path("RVC_VOICES_DIR", os.path.join(HERE, "voices")))
MODELS_DIR = _env_path("VL_MODELS_DIR", _env_path("RVC_MODELS_DIR", os.path.join(WS, "cloud-pack", "voice")))
BASE_MODEL_FILES = ("contentvec.onnx", "rmvpe.onnx", "mel_basis.npy")
VOICE_FILES = ("voice.onnx", "index.npy", "rvc.json", "meta.json", "reference.wav")

# --- accounts directory (with migration from the legacy `winaccounts/`) ----- #
def _resolve_accounts_dir() -> str:
    env = (os.environ.get("VL_ACCOUNTS_DIR") or os.environ.get("RVC_ACCOUNTS_DIR") or "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    accounts = os.path.join(HERE, "accounts")
    legacy = os.path.join(HERE, "winaccounts")
    if not os.path.isdir(accounts) and os.path.isdir(legacy):
        # One-time migration: rename winaccounts/ -> accounts/ (fall back to
        # using the legacy directory in place if the rename is not possible).
        try:
            os.rename(legacy, accounts)
        except OSError:
            return legacy
    return accounts


ACCOUNTS = _resolve_accounts_dir()
LEGACY_ACCOUNTS = os.path.join(HERE, "winaccounts")
PYCOLAB = _env_path("RVC_PYCOLAB", _env_path("VL_PYCOLAB", os.path.join(HERE, "pycolab")))
PYCOLAB_PY = (os.path.join(PYCOLAB, "Scripts", "python.exe") if IS_WIN
              else os.path.join(PYCOLAB, "bin", "python3"))
LEGACY_COLAB = (os.path.join(PYCOLAB, "Scripts", "colab.exe") if IS_WIN
                else os.path.join(PYCOLAB, "bin", "colab"))
SSH_KEY = os.path.join(os.path.expanduser("~"), ".ssh", "id_ed25519")
LOGS = os.path.join(HERE, "logs")
SESSION = os.environ.get("RVC_COLAB_SESSION", "rvc")
CLOUD_PORT = 8788
RUNTIME_PORT = 8765
HTTP_PORT = int(os.environ.get("RVC_HTTP_PORT", "19000"))
UPLOAD_PORT = int(os.environ.get("RVC_UPLOAD_PORT", "19002"))

# --- hidden console windows ------------------------------------------------- #
# The launcher runs under pythonw with no console; every child console process
# (colab.exe, taskkill, ssh, http server) would otherwise flash a black window
# on the user's desktop.  Windows-only: on POSIX these kwargs must stay empty.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0x08000000 if IS_WIN else 0


def _hidden_si():
    """STARTUPINFO that asks Windows to show the child window minimized/hidden."""
    if not IS_WIN:
        return None
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        return si
    except Exception:  # noqa: BLE001
        return None


def _hidden_kwargs() -> dict:
    """Keyword args hiding the console window for subprocess.run/Popen."""
    kw: dict = {}
    if IS_WIN:
        kw["creationflags"] = CREATE_NO_WINDOW
        si = _hidden_si()
        if si is not None:
            kw["startupinfo"] = si
    return kw


def _popen_hidden(args, **kw) -> subprocess.Popen:
    """subprocess.Popen with no visible console window (pythonw launcher)."""
    kw.update(_hidden_kwargs())
    return subprocess.Popen(args, **kw)


def _run_hidden(args, **kw) -> subprocess.CompletedProcess:
    """subprocess.run with no visible console window."""
    kw.update(_hidden_kwargs())
    return subprocess.run(args, **kw)


def account_dir(n: int) -> str:
    return os.path.join(ACCOUNTS, "account%d" % int(n))


def account_env(n: int) -> dict:
    """Env that isolates colab-cli state for account n (all OSes).

    Every platform gets the full set (HOME/USERPROFILE/APPDATA/LOCALAPPDATA and
    XDG_CONFIG_HOME/XDG_DATA_HOME/XDG_CACHE_HOME) pointing into the account
    profile: Windows colab-cli/keyring use APPDATA/LOCALAPPDATA, macOS/Linux
    use HOME and XDG_*.  PYTHON_KEYRING_BACKEND forces the plaintext file
    keyring (keyring_pass.cfg) so no OS keychain / D-Bus is ever touched.
    """
    a = account_dir(n)
    env = dict(os.environ)
    env["USERPROFILE"] = a
    env["HOME"] = a
    env["APPDATA"] = os.path.join(a, "AppData", "Roaming")
    env["LOCALAPPDATA"] = os.path.join(a, "AppData", "Local")
    env["XDG_CONFIG_HOME"] = os.path.join(a, ".config")
    env["XDG_DATA_HOME"] = os.path.join(a, ".local", "share")
    env["XDG_CACHE_HOME"] = os.path.join(a, ".cache")
    env["PYTHON_KEYRING_BACKEND"] = "keyrings.alt.file.PlaintextKeyring"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _runtime_colab_candidates() -> list[str]:
    """colab-cli executables next to the bundled runtime python (installed build)."""
    out: list[str] = []
    try:
        # vl.paths.runtime_python() knows the bundled layout (runtime/python on
        # Windows; runtime/python/bin/python3 elsewhere); computed locally too so
        # the voice module works without vl/ on sys.path.
        root = WS
        if IS_WIN:
            pythons = [os.path.join(root, "runtime", "python", "python.exe"),
                       os.path.join(root, "runtime", "python", "Scripts", "python.exe")]
            rels = [("Scripts", "colab.exe"), ("bin", "colab.exe"), ("colab.exe",)]
        else:
            pythons = [os.path.join(root, "runtime", "python", "bin", "python3"),
                       os.path.join(root, "runtime", "python", "bin", "python")]
            rels = [("bin", "colab"), ("colab",)]
        for py in pythons:
            if not os.path.isfile(py):
                continue
            base = os.path.dirname(py)
            for rel in rels:
                cand = os.path.join(base, *rel)
                if os.path.isfile(cand):
                    out.append(cand)
    except Exception:  # noqa: BLE001
        pass
    return out


_LAST_COLAB = ""  # remembered by find_colab() for run_colab()'s python fallback
_COLAB_CACHE: str | None = None  # resolved once per process ("" = nothing usable)
_COLAB_EXE_OK: dict[str, bool] = {}  # console-script path -> actually launches?
_COLAB_PROBE_DIR = os.path.join(LOGS, "_colab_probe")


def _colab_probe_env() -> dict:
    """Isolated scratch profile for probing colab-cli (never touches accounts)."""
    try:
        os.makedirs(os.path.join(_COLAB_PROBE_DIR, ".config", "colab-cli"), exist_ok=True)
        os.makedirs(os.path.join(_COLAB_PROBE_DIR, "AppData", "Local"), exist_ok=True)
    except OSError:
        pass
    env = dict(os.environ)
    env.update({
        "HOME": _COLAB_PROBE_DIR, "USERPROFILE": _COLAB_PROBE_DIR,
        "APPDATA": os.path.join(_COLAB_PROBE_DIR, "AppData", "Roaming"),
        "LOCALAPPDATA": os.path.join(_COLAB_PROBE_DIR, "AppData", "Local"),
        "XDG_CONFIG_HOME": os.path.join(_COLAB_PROBE_DIR, ".config"),
        "XDG_DATA_HOME": os.path.join(_COLAB_PROBE_DIR, ".local", "share"),
        "XDG_CACHE_HOME": os.path.join(_COLAB_PROBE_DIR, ".cache"),
        "PYTHON_KEYRING_BACKEND": "keyrings.alt.file.PlaintextKeyring",
        "PYTHONIOENCODING": "utf-8",
    })
    return env


def _colab_exe_works(path: str) -> bool:
    """True when a pip console-script launcher can really start colab-cli.

    pip-generated launchers (``colab.exe`` on Windows, ``colab`` on POSIX)
    embed the *build machine's* absolute interpreter path:
      Windows: '#!C:\\...\\runtime\\python\\python.exe' inside colab.exe
      POSIX:   '#!/home/runner/work/.../runtime/python/bin/python3'
    Once the app is installed into another directory the launcher fails
    (exit 1 / ENOENT), so every launcher is probed once before use.
    """
    key = os.path.abspath(path)
    if key in _COLAB_EXE_OK:
        return _COLAB_EXE_OK[key]
    ok = False
    try:
        p = _run_hidden([path, "--help"], capture_output=True, timeout=30,
                        env=_colab_probe_env(), stdin=subprocess.DEVNULL)
        ok = (p.returncode == 0
              and b"Usage:" in (p.stdout or b"") + (p.stderr or b""))
    except Exception:  # noqa: BLE001
        ok = False
    _COLAB_EXE_OK[key] = ok
    return ok


def _colab_module_works() -> bool:
    """True when ``<python> -c 'from colab_cli.cli import main; main()'`` runs.

    Location-independent: works in any install directory and across OSes, so it
    is the fallback when pip's console scripts still point at the build path.
    """
    py = _python_for_colab()
    if not py or not os.path.isfile(py):
        return False
    try:
        p = _run_hidden([py, "-c", "from colab_cli.cli import main; main()", "--help"],
                        capture_output=True, timeout=30, env=_colab_probe_env(),
                        stdin=subprocess.DEVNULL)
        return p.returncode == 0 and b"Usage:" in (p.stdout or b"") + (p.stderr or b"")
    except Exception:  # noqa: BLE001
        return False


def _python_for_colab() -> str:
    """Interpreter that has colab_cli installed (bundled runtime, legacy, current)."""
    cands = []
    try:
        root = WS
        if IS_WIN:
            cands += [os.path.join(root, "runtime", "python", "python.exe"),
                      os.path.join(root, "runtime", "python", "Scripts", "python.exe")]
        else:
            cands += [os.path.join(root, "runtime", "python", "bin", "python3"),
                      os.path.join(root, "runtime", "python", "bin", "python")]
    except Exception:  # noqa: BLE001
        pass
    cands += [PYCOLAB_PY, sys.executable]
    for py in cands:
        if py and os.path.isfile(py):
            return py
    return sys.executable


def find_colab() -> str:
    """Resolve a working colab-cli entry point (cached per process).

    Resolution order:
      1. ``voice/pycolab/.../colab(.exe)`` (dev checkout, gitignored) — if it
         actually runs;
      2. ``colab(.exe)`` next to the bundled runtime python — if it runs;
      3. ``colab`` on PATH — if it runs;
      4. ``python -c 'from colab_cli.cli import main; main()'`` module mode
         (location-independent, works after the app is moved/installed).
    Returns "" when nothing usable is found (run_colab then reports a clear
    error instead of an opaque spawn failure).

    NOTE: pip console-script launchers embed the build machine's absolute
    interpreter path inside the executable/script, so an installed build's
    ``colab.exe`` (Windows) or ``colab`` (Linux/macOS) can point at a path that
    no longer exists.  Every candidate is therefore probed once (``--help``),
    and broken launchers fall through to module mode.
    """
    global _LAST_COLAB, _COLAB_CACHE
    if _COLAB_CACHE is not None:
        _LAST_COLAB = _COLAB_CACHE
        return _COLAB_CACHE
    cands = [LEGACY_COLAB] + _runtime_colab_candidates()
    for c in cands:
        if c and os.path.isfile(c) and _colab_exe_works(c):
            _COLAB_CACHE = _LAST_COLAB = c
            return c
    w = shutil.which("colab")
    if w and _colab_exe_works(w):
        _COLAB_CACHE = _LAST_COLAB = w
        return w
    if _colab_module_works():
        _COLAB_CACHE = _LAST_COLAB = "__module__"
        return "__module__"
    _COLAB_CACHE = _LAST_COLAB = ""
    return ""


def reset_colab_cache() -> None:
    """Forget the cached colab-cli resolution (tests / after installing it)."""
    global _COLAB_CACHE, _LAST_COLAB
    _COLAB_CACHE = None
    _LAST_COLAB = ""
    _COLAB_EXE_OK.clear()


def colab_command() -> list[str]:
    """Full argv prefix for invoking colab-cli (executable or python module)."""
    c = find_colab()
    if c == "__module__":
        return [_python_for_colab(), "-c", "from colab_cli.cli import main; main()"]
    return [c]


def python_for_colab() -> str:
    """Public: interpreter that can run colab_cli / login_helper (runtime, legacy, current)."""
    return _python_for_colab()


def colab_ready() -> bool:
    """True when a working colab-cli entry point (exe or module mode) is available."""
    return bool(find_colab())


def install_info() -> dict:
    """Diagnostics: what colab-cli entry point will be used and why."""
    return {
        "colab": find_colab(),
        "colab_cmd": colab_command(),
        "python": _python_for_colab(),
        "launchers": dict(_COLAB_EXE_OK),
        "candidates": ([LEGACY_COLAB] if LEGACY_COLAB else []) + _runtime_colab_candidates(),
    }


def run_colab(n: int, args: list[str], timeout: float = 120.0, stdin_text: str | None = None,
              extra_env: dict | None = None) -> tuple[int, str]:
    env = account_env(n)
    if extra_env:
        env.update(extra_env)
    cmd = colab_command()
    if not cmd or not cmd[0]:
        return 1, "colab-cli не найден (voice/pycolab, runtime или PATH)"
    try:
        p = _run_hidden(cmd + list(args), env=env,
                        input=(stdin_text.encode("utf-8") if stdin_text is not None else None),
                        capture_output=True, timeout=timeout)
        out = (p.stdout or b"").decode("utf-8", "replace") + (p.stderr or b"").decode("utf-8", "replace")
        return p.returncode, out
    except subprocess.TimeoutExpired as e:
        out = ""
        for s in (e.stdout, e.stderr):
            if isinstance(s, bytes):
                out += s.decode("utf-8", "replace")
        return 124, out + "\nTIMEOUT after %.0fs" % timeout
    except Exception as e:  # noqa: BLE001
        return 1, "spawn failed: %r" % (e,)


# --------------------------------------------------------------------------- #
# account registry
# --------------------------------------------------------------------------- #
def _read_email(n: int) -> str:
    try:
        with open(os.path.join(account_dir(n), "email.txt"), encoding="utf-8") as f:
            return f.read().strip().splitlines()[0].strip()
    except Exception:
        return ""


def _x_roots() -> list[str]:
    """Account roots to inspect (ACCOUNTS plus the legacy dir if it still exists)."""
    roots = [ACCOUNTS]
    if os.path.isdir(LEGACY_ACCOUNTS) and os.path.abspath(LEGACY_ACCOUNTS) not in {
            os.path.abspath(r) for r in roots}:
        roots.append(LEGACY_ACCOUNTS)
    return roots


def _account_roots() -> list[str]:
    """All directories that can hold accountN profiles (handles migration)."""
    out = []
    for r in _x_roots():
        if r and os.path.isdir(r):
            out.append(r)
    return out


def _has_token(n: int) -> bool:
    """True when the account profile holds a colab-cli OAuth token.

    The keyring file path differs by OS:
      * Windows: <profile>/AppData/Local/Python Keyring/keyring_pass.cfg
      * Linux:   <profile>/.local/share/python_keyring/keyring_pass.cfg
      * macOS:   <profile>/Library/... or XDG data dir (keyrings.alt fallback)
    so search recursively under the account dir, and also accept the legacy
    plaintext token at <profile>/.config/colab-cli/token.json.
    """
    dirs = [os.path.join(r, "account%d" % int(n)) for r in _account_roots()]
    dirs.append(account_dir(n))
    seen: set[str] = set()
    for a in dirs:
        if not a or a in seen or not os.path.isdir(a):
            continue
        seen.add(a)
        legacy = os.path.join(a, ".config", "colab-cli", "token.json")
        try:
            if os.path.isfile(legacy) and os.path.getsize(legacy) > 20:
                with open(legacy, encoding="utf-8", errors="replace") as f:
                    if "token" in f.read(4096):
                        return True
        except Exception:  # noqa: BLE001
            pass
        try:
            for root, _dirs, files in os.walk(a):
                if "keyring_pass.cfg" not in files:
                    continue
                kp = os.path.join(root, "keyring_pass.cfg")
                try:
                    with open(kp, encoding="utf-8", errors="replace") as f:
                        txt = f.read()
                except Exception:  # noqa: BLE001
                    continue
                if "oauth_5ftoken" in txt or "oauth_token" in txt:
                    return True
        except Exception:  # noqa: BLE001
            pass
    return False


def account_numbers() -> list[int]:
    out: list[int] = []
    for root in _account_roots():
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            if not name.startswith("account"):
                continue
            try:
                n = int(name[len("account"):])
            except ValueError:
                continue
            if os.path.isdir(os.path.join(root, name)):
                out.append(n)
    return sorted(out)


def list_accounts() -> list[dict]:
    """[{n, email, ok}] for every account directory that has a token."""
    out = []
    for n in account_numbers():
        if not _has_token(n):
            continue
        email = _read_email(n)
        out.append({"n": n, "email": email, "ok": True})
    return out


def ensure_account_dir(n: int) -> str:
    a = account_dir(n)
    dirs = [
        os.path.join(a, "AppData", "Local", "Python Keyring"),
        os.path.join(a, "AppData", "Roaming"),
        os.path.join(a, ".config", "colab-cli"),
        os.path.join(a, ".local", "share", "python_keyring"),
        os.path.join(a, ".cache"),
    ]
    for sub in dirs:
        os.makedirs(sub, exist_ok=True)
    kp = os.path.join(a, ".config", "colab-cli", "settings.json")
    if not os.path.isfile(kp):
        try:
            with open(kp, "w", encoding="utf-8") as f:
                f.write('{"enable_update_check": false}')
        except Exception:
            pass
    return a


def next_account_number() -> int:
    nums = account_numbers()
    return (max(nums) + 1) if nums else 1


def active_account() -> int:
    try:
        with open(os.path.join(ACCOUNTS, "active"), encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except Exception:
        return 0


def set_active(n: int) -> None:
    os.makedirs(ACCOUNTS, exist_ok=True)
    with open(os.path.join(ACCOUNTS, "active"), "w", encoding="utf-8") as f:
        f.write(str(int(n)))


def _failed_until(n: int) -> float:
    try:
        with open(os.path.join(account_dir(n), "failed_until"), encoding="utf-8") as f:
            return float(f.read().strip() or 0)
    except Exception:
        return 0.0


def mark_failed(n: int, secs: int) -> None:
    ensure_account_dir(n)
    with open(os.path.join(account_dir(n), "failed_until"), "w", encoding="utf-8") as f:
        f.write(str(int(time.time()) + int(secs)))


def clear_failed(n: int) -> None:
    try:
        os.remove(os.path.join(account_dir(n), "failed_until"))
    except OSError:
        pass


def account_order(exclude: int = 0) -> list[int]:
    """Fresh accounts first (excluding `exclude`), then cooled ones, then excluded last."""
    now = time.time()
    accts = [a["n"] for a in list_accounts()]
    fresh = [n for n in accts if _failed_until(n) <= now and n != exclude]
    cooled = [n for n in accts if _failed_until(n) > now and n != exclude]
    exc = [n for n in accts if n == exclude]
    exc.sort(key=lambda n: 0 if _failed_until(n) <= now else 1)
    return fresh + cooled + exc


def email_for(n: int) -> str:
    email = _read_email(n)
    if email:
        return email
    rc, out = run_colab(n, ["whoami"], timeout=45)
    for ln in out.splitlines():
        if ln.startswith("Email:"):
            email = ln.split(":", 1)[1].strip()
            try:
                with open(os.path.join(account_dir(n), "email.txt"), "w", encoding="utf-8") as f:
                    f.write(email + "\n")
            except Exception:
                pass
            return email
    return ""


# --------------------------------------------------------------------------- #
# sessions + tunnel
# --------------------------------------------------------------------------- #
def session_status(n: int, session: str = SESSION) -> str:
    """'t4' | 'other' | 'none'."""
    orc, out = run_colab(n, ["status", "-s", session], timeout=75)
    if "Hardware: T4" in out:
        return "t4"
    if "Hardware:" in out:
        return "other"
    if _blank(out) or is_transient(out) or "not found" in out.lower():
        # unclear (network hiccup / lost reply): retry once; NEVER turn an
        # unknown answer into "no T4" (that made bringup create spare T4s).
        rc, out = run_colab(n, ["status", "-s", session], timeout=75)
        if "Hardware: T4" in out:
            return "t4"
        if "Hardware:" in out:
            return "other"
    return "none"


def sessions_list(n: int, timeout: float = 60.0) -> str:
    rc, out = run_colab(n, ["sessions"], timeout=timeout)
    return out


def stop_session(n: int, session: str = SESSION) -> None:
    run_colab(n, ["stop", "-s", session], timeout=90)


def is_transient(out: str) -> bool:
    return any(k in out for k in (
        "Network is unreachable", "ConnectionError", "Connection was lost", "Connection aborted",
        "Max retries exceeded", "WebSocket connection failed", "Timeout waiting for output",
        "Failed to establish a new connection", "Remote end closed", "Connection reset",
        "HTTPSConnectionPool", "NewConnectionError", "SSLError", "Broken pipe",
        "spawn failed", "TIMEOUT after", "TimeoutError",
    ))


def _looks_transient_result(rc: int, out: str, timed_out: bool = False) -> bool:
    """True when a colab-cli call failed for a network/runtime hiccup (not a real answer)."""
    if timed_out or rc == 124:
        return True
    if is_transient(out or ""):
        return True
    return False


def _blank(out: str) -> bool:
    return not (out or "").strip()


def ensure_t4(n: int, session: str = SESSION, attempts: int = 3, log=None, stop_other: bool = True) -> tuple[bool, str]:
    """Make sure account n has a T4 runtime. Returns (ok, reason).

    reason is one of: reused | created | no T4 capacity | status unknown.
    An unclear `colab status` answer is retried and never treated as
    "no T4" (so a live runtime is not duplicated).
    """
    def say(m):
        if log:
            log(m)

    st = session_status(n, session)
    if st == "t4":
        say("аккаунт %d: сессия '%s' уже T4" % (n, session))
        return True, "reused"
    if st == "other" and stop_other:
        say("аккаунт %d: сессия '%s' не T4 — останавливаю" % (n, session))
        stop_session(n, session)
    last_reason = "no T4 capacity"
    for i in range(1, attempts + 1):
        say("аккаунт %d: создаю Colab T4 (попытка %d/%d)…" % (n, i, attempts))
        rc, out = run_colab(n, ["new", "-s", session, "--gpu", "T4"], timeout=300)
        if "503" in out or "capacity" in out.lower():
            say("аккаунт %d: нет свободной T4 (503), попытка %d/%d" % (n, i, attempts))
            last_reason = "no T4 capacity"
            time.sleep(5)
            continue
        if is_transient(out):
            say("аккаунт %d: сеть подвела при создании T4, повтор…" % n)
            last_reason = "no T4 capacity"
            time.sleep(6)
            continue
        # `colab new` returned: verify the session state (with retries).
        for _ in range(3):
            if session_status(n, session) == "t4":
                say("аккаунт %d: T4 готова" % n)
                return True, "created"
            time.sleep(2)
        last_reason = "status unknown"
        if i < attempts:
            time.sleep(4)
    return False, last_reason


def tunnel_listening(port: int = CLOUD_PORT) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex(("127.0.0.1", port)) == 0


def tunnel_owner(port: int = CLOUD_PORT) -> int:
    try:
        with open(os.path.join(LOGS, "win_ssh_tunnel_%d.owner" % port), encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except Exception:
        return 0


def find_ssh() -> str:
    """ssh executable for this OS (OpenSSH on Windows 10+, /usr/bin/ssh elsewhere)."""
    if IS_WIN:
        cands = [
            os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe"),
            r"C:\Windows\System32\OpenSSH\ssh.exe",
        ]
        for c in cands:
            if os.path.isfile(c):
                return c
        w = shutil.which("ssh")
        return w or cands[0]
    w = shutil.which("ssh")
    if w:
        return w
    for c in ("/usr/bin/ssh", "/usr/local/bin/ssh", "/opt/homebrew/bin/ssh"):
        if os.path.isfile(c):
            return c
    return "ssh"


def find_ssh_keygen() -> str:
    """ssh-keygen executable (Windows OpenSSH, /usr/bin, Homebrew)."""
    if IS_WIN:
        cands = [
            os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh-keygen.exe"),
            r"C:\Windows\System32\OpenSSH\ssh-keygen.exe",
        ]
        for c in cands:
            if os.path.isfile(c):
                return c
        return shutil.which("ssh-keygen") or cands[0]
    w = shutil.which("ssh-keygen")
    if w:
        return w
    for c in ("/usr/bin/ssh-keygen", "/usr/local/bin/ssh-keygen", "/opt/homebrew/bin/ssh-keygen"):
        if os.path.isfile(c):
            return c
    return "ssh-keygen"


def ensure_ssh_key() -> bool:
    """Create ~/.ssh/id_ed25519 (no passphrase) when missing. True if the key exists."""
    if os.path.isfile(SSH_KEY):
        return True
    try:
        os.makedirs(os.path.dirname(SSH_KEY), exist_ok=True)
        try:
            os.chmod(os.path.dirname(SSH_KEY), 0o700)
        except OSError:
            pass
        kg = find_ssh_keygen()
        if not kg:
            return False
        subprocess.run([kg, "-t", "ed25519", "-N", "", "-f", SSH_KEY, "-q"],
                       capture_output=True, timeout=60, **_hidden_kwargs())
    except Exception:  # noqa: BLE001
        pass
    return os.path.isfile(SSH_KEY)


def _quote_proxy(arg: str) -> str:
    """Quote one ProxyCommand argument for the OpenSSH config parser of this OS.

    Windows ssh.exe accepts double quotes; POSIX shells need single quotes
    (paths may contain spaces, e.g. macOS Application Support / user folders).
    """
    if IS_WIN:
        return '"%s"' % arg.replace('"', '\\"')
    return "'" + arg.replace("'", "'\"'\"'") + "'"


def _ssh_config(session: str) -> str:
    """Write an ssh config that routes colab-runtime through colab-cli proxy."""
    os.makedirs(LOGS, exist_ok=True)
    cfg = os.path.join(LOGS, "ssh_config" if not IS_WIN else "win_ssh_config")
    colab = find_colab()
    if colab == "__module__":
        # module fallback: run the interpreter with -c; quote per OS
        py = _python_for_colab()
        if IS_WIN:
            proxy = '"%s" -c "from colab_cli.cli import main; main()" ssh --proxy-mode -s %s --identity "%s"' % (
                py, session, SSH_KEY)
        else:
            proxy = "%s -c %s ssh --proxy-mode -s %s --identity %s" % (
                _quote_proxy(py), _quote_proxy("from colab_cli.cli import main; main()"),
                session, _quote_proxy(SSH_KEY))
    elif IS_WIN:
        proxy = '"%s" ssh --proxy-mode -s %s --identity "%s"' % (colab, session, SSH_KEY)
    else:
        proxy = "%s ssh --proxy-mode -s %s --identity %s" % (
            _quote_proxy(colab), session, _quote_proxy(SSH_KEY))
    known = "NUL" if IS_WIN else "/dev/null"
    text = (
        "Host colab-runtime\n"
        "  HostName colab-runtime\n"
        "  User root\n"
        "  StrictHostKeyChecking no\n"
        "  UserKnownHostsFile %s\n"
        "  LogLevel ERROR\n"
        "  ExitOnForwardFailure yes\n"
        "  ServerAliveInterval 20\n"
        "  ServerAliveCountMax 3\n"
        "  ProxyCommand %s\n"
        % (known, proxy)
    )
    with open(cfg, "w", encoding="utf-8") as f:
        f.write(text)
    return cfg


def _win_ssh_config(session: str) -> str:
    """Backward-compatible alias for _ssh_config (old name kept for callers)."""
    return _ssh_config(session)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if IS_WIN:
        try:
            r = _run_hidden(["tasklist", "/FI", "PID eq %d" % pid, "/NH"],
                            capture_output=True, timeout=10)
            return str(pid) in (r.stdout or b"").decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def kill_tunnel(port: int = CLOUD_PORT) -> None:
    """Stop the SSH tunnel process for `port` (taskkill on Windows, kill on POSIX)."""
    pidfile = os.path.join(LOGS, "win_ssh_tunnel_%d.pid" % port)
    pid = 0
    try:
        with open(pidfile, encoding="utf-8") as f:
            pid = int(f.read().strip())
    except Exception:  # noqa: BLE001
        pid = 0
    if pid > 0:
        if IS_WIN:
            try:
                _run_hidden(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=20)
            except Exception:  # noqa: BLE001
                pass
        else:
            # ssh is started in its own process group (start_new_session=True):
            # signal the group first, then the pid itself (ssh may have forked).
            for fn in (lambda: os.killpg(os.getpgid(pid), signal.SIGTERM),
                       lambda: os.kill(pid, signal.SIGTERM)):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(0.4)
            if _pid_alive(pid):
                for fn in (lambda: os.killpg(os.getpgid(pid), signal.SIGKILL),
                           lambda: os.kill(pid, signal.SIGKILL)):
                    try:
                        fn()
                    except Exception:  # noqa: BLE001
                        pass
    try:
        os.remove(pidfile)
    except OSError:
        pass
    try:
        os.remove(os.path.join(LOGS, "win_ssh_tunnel_%d.owner" % port))
    except OSError:
        pass


def ensure_tunnel(n: int, port: int = CLOUD_PORT, session: str = SESSION, log=None, timeout: float = 45.0) -> bool:
    """Open the SSH tunnel: local 8788->8765, reverse 19000/19002."""
    def say(m):
        if log:
            log(m)

    if tunnel_listening(port) and tunnel_owner(port) == n:
        say("туннель уже поднят на 127.0.0.1:%d" % port)
        return True
    if tunnel_listening(port):
        kill_tunnel(port)
        time.sleep(1.0)
    ensure_ssh_key()
    cfg = _ssh_config(session)
    env = account_env(n)
    args = [find_ssh(), "-i", SSH_KEY, "-F", cfg, "-N",
            "-L", "127.0.0.1:%d:127.0.0.1:%d" % (port, RUNTIME_PORT),
            "-R", "127.0.0.1:%d:127.0.0.1:%d" % (HTTP_PORT, HTTP_PORT),
            "-R", "127.0.0.1:%d:127.0.0.1:%d" % (UPLOAD_PORT, UPLOAD_PORT),
            "colab-runtime"]
    out_path = os.path.join(LOGS, "win_ssh_tunnel_%d.out" % port)
    err_path = os.path.join(LOGS, "win_ssh_tunnel_%d.err" % port)
    for attempt in (1, 2):
        fout = open(out_path, "w", encoding="utf-8", errors="replace")
        ferr = open(err_path, "w", encoding="utf-8", errors="replace")
        kw = _hidden_kwargs()
        if not IS_WIN:
            kw["start_new_session"] = True  # own process group -> killpg works
        p = _popen_hidden(args, env=env, stdout=fout, stderr=ferr, **kw)
        with open(os.path.join(LOGS, "win_ssh_tunnel_%d.pid" % port), "w", encoding="utf-8") as f:
            f.write(str(p.pid))
        t0 = time.time()
        while time.time() - t0 < timeout:
            time.sleep(0.5)
            if tunnel_listening(port):
                with open(os.path.join(LOGS, "win_ssh_tunnel_%d.owner" % port), "w", encoding="utf-8") as f:
                    f.write(str(n))
                say("туннель поднят на 127.0.0.1:%d (%.0f c)" % (port, time.time() - t0))
                return True
            if p.poll() is not None:
                break
        try:
            p.kill()
        except Exception:
            pass
        tail = ""
        try:
            with open(err_path, encoding="utf-8", errors="replace") as f:
                tail = f.read()[-400:].replace("\n", " ")
        except Exception:
            pass
        say("туннель не поднялся (попытка %d): %s" % (attempt, tail))
        kill_tunnel(port)
        time.sleep(1.5)
    return False


# --------------------------------------------------------------------------- #
# vm exec / file push / fetch
# --------------------------------------------------------------------------- #
EXEC_MARKER = "[[exec-ok]]"


def vm_exec(n: int, code: str, timeout: float = 90.0, session: str = SESSION, retries: int = 3,
            retry_sleep: float = 4.0) -> str:
    """Run a Python snippet in the runtime kernel via colab exec (stdin).

    A colab-cli call can fail transiently (proxy reset / network unreachable /
    timeout) or come back with EMPTY output even though the kernel ran the code
    (the 05:31 incident: server_streaming.py / rvc_onnx.py "загрузка не удалась:
    <пусто>").  Empty output, transient network text and "Session 'x' not found"
    are all retried here; only a real (non-empty, non-transient) answer is
    returned as final.
    """
    if EXEC_MARKER not in code:
        code = code + "\nprint('%s')\n" % EXEC_MARKER
    last = ""
    for attempt in range(1, max(1, retries) + 1):
        rc, out = run_colab(n, ["exec", "-s", session, "--timeout", str(int(timeout))],
                            timeout=timeout + 50, stdin_text=code)
        out = out or ""
        last = out
        if not _looks_transient_result(rc, out) and not _blank(out) and "Session '" not in out:
            return out
        # transient / empty: wait a little longer each time (1x, 2x, 2x…)
        if attempt < retries:
            time.sleep(retry_sleep * min(2, attempt))
    return last


def vm_health(port: int = CLOUD_PORT, timeout: float = 6.0) -> dict | None:
    try:
        req = urllib.request.Request("http://127.0.0.1:%d/health" % port, headers={"Connection": "close"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def remote_matches(n: int, remote_path: str, want: int, timeout: float = 60.0) -> bool:
    """True when the runtime already has `remote_path` with exactly `want` bytes."""
    rp = remote_path.replace("\\", "/")
    out = vm_exec(n, (
        "import os\n"
        "p = %s\n"
        "print('SIZECHECK', os.path.getsize(p) if os.path.isfile(p) else -1)\n" % json.dumps(rp)
    ), timeout=timeout, retries=3)
    for ln in (out or "").splitlines():
        ln = ln.strip()
        if ln.startswith("SIZECHECK "):
            try:
                return int(ln.split()[1]) == int(want)
            except Exception:  # noqa: BLE001
                pass
    return False


def push_file(n: int, local_path: str, remote_path: str, log=None, attempts: int = 4) -> bool:
    """Push a small text file into the runtime via base64 over colab exec.

    Tries base64-over-exec several times (vm_exec itself already retries
    transient/empty results); after that we fall back to asking the runtime to
    pull the file from the PC's static server (19000) — the same mechanism
    used for the big voice pack — and only fail when the remote size still
    does not match after a final verification.
    """
    import base64

    def say(m):
        if log:
            log(m)

    name = os.path.basename(local_path)
    with open(local_path, "rb") as f:
        data = f.read()
    want = len(data)
    b64 = base64.b64encode(data).decode("ascii")
    rp = remote_path.replace("\\", "/")
    script = (
        "import base64, os\n"
        "data = base64.b64decode('%s')\n"
        "rp = %s\n"
        "os.makedirs(os.path.dirname(rp), exist_ok=True)\n"
        "tmp = rp + '.part'\n"
        "open(tmp, 'wb').write(data)\n"
        "os.replace(tmp, rp)\n"
        "print('WROTE', os.path.getsize(rp))\n" % (b64, json.dumps(rp))
    )
    for attempt in range(1, max(1, attempts) + 1):
        out = vm_exec(n, script, timeout=90, retries=2)
        if ("WROTE %d" % want) in (out or ""):
            say("загружено %s (%d байт)" % (name, want))
            return True
        if _blank(out) or is_transient(out):
            say("загрузка %s: пустой/сетевой ответ, повтор %d/%d" % (name, attempt, attempts))
            time.sleep(3)
            continue
        say("загрузка %s не удалась (попытка %d): %s" % (name, attempt, (out or "").strip()[-200:]))
        time.sleep(2)
    # Fallback 1: pull from PC static server (reverse tunnel 19000). The static
    # server root is the app root (WS), so the URL path is the file's path
    # relative to WS (works for voice/*.py and for anything under the app root).
    rel = None
    try:
        rp_rel = os.path.relpath(os.path.abspath(local_path), os.path.abspath(WS))
        if not rp_rel.startswith(".."):
            rel = rp_rel.replace(os.sep, "/")
    except Exception:  # noqa: BLE001
        rel = None
    if not rel:
        rel = "voice/" + name
    say("загрузка %s через exec не удалась — тяну с ПК через 19000" % name)
    if pull_from_pc(n, rel, remote_path, log=say):
        if remote_matches(n, remote_path, want):
            say("загружено %s (pull с ПК, %d байт)" % (name, want))
            return True
    # Fallback 2: one more verification (exec may have written it but lost the reply)
    if remote_matches(n, remote_path, want):
        say("загружено %s (подтверждено проверкой размера, %d байт)" % (name, want))
        return True
    say("загрузка %s не удалась: файла нет или неверный размер на рантайме" % name)
    return False


def pull_from_pc(n: int, rel_path: str, remote_path: str, log=None) -> bool:
    """Runtime pulls a file from this PC's static server (127.0.0.1:19000 over the
    reverse SSH forward). Skips files already present with the same size.
    Much more reliable than base64-pushing large files through colab exec."""
    def say(m):
        if log:
            log(m)

    src = os.path.join(WS, rel_path.replace("/", os.sep))
    want = os.path.getsize(src) if os.path.isfile(src) else 0
    if not want:
        say("нет локального файла %s" % rel_path)
        return False
    rp = remote_path.replace("\\", "/")
    # URL-encode the relative path (spaces / cyrillic in workspace paths)
    url_path = "/".join(urllib.parse.quote(part) for part in rel_path.replace("\\", "/").split("/"))
    script = (
        "import os, time, urllib.request\n"
        "url = 'http://127.0.0.1:%d/%s'\n"
        "dst = %s\n"
        "want = %d\n"
        "os.makedirs(os.path.dirname(dst), exist_ok=True)\n"
        "if os.path.isfile(dst) and os.path.getsize(dst) == want:\n"
        "    print('PULL_SKIP', want)\n"
        "else:\n"
        "    last = None\n"
        "    for k in range(4):\n"
        "        try:\n"
        "            tmp = dst + '.part'\n"
        "            with urllib.request.urlopen(url, timeout=120) as r, open(tmp, 'wb') as f:\n"
        "                while True:\n"
        "                    b = r.read(1 << 20)\n"
        "                    if not b: break\n"
        "                    f.write(b)\n"
        "            if os.path.getsize(tmp) != want:\n"
        "                raise IOError('size %%d != %%d' %% (os.path.getsize(tmp), want))\n"
        "            os.replace(tmp, dst)\n"
        "            print('PULL_OK', want)\n"
        "            last = None\n"
        "            break\n"
        "        except Exception as e:\n"
        "            last = e\n"
        "            time.sleep(2)\n"
        "    if last is not None:\n"
        "        print('PULL_ERR', repr(last))\n"
        % (HTTP_PORT, url_path, json.dumps(rp), want)
    )
    for attempt in range(1, 4):
        out = vm_exec(n, script, timeout=120, retries=2)
        if "PULL_OK" in out or "PULL_SKIP" in out:
            say("файл на рантайме: %s (%d байт)" % (os.path.basename(remote_path), want))
            return True
        if _blank(out) or is_transient(out) or "PULL_ERR" in out:
            say("pull %s: сеть подвела, повтор %d/3" % (os.path.basename(remote_path), attempt))
            time.sleep(4)
            continue
        say("pull %s не удался: %s" % (os.path.basename(remote_path), (out or "").strip()[-200:]))
        time.sleep(2)
    # last chance: the pull may have landed while the reply was lost
    if remote_matches(n, remote_path, want):
        say("файл на рантайме: %s (%d байт, подтверждено проверкой)" % (os.path.basename(remote_path), want))
        return True
    return False


def vm_file_size(n: int, remote_path: str, timeout: float = 60.0) -> int:
    out = vm_exec(n, "import os\np=%s\nprint('SZ', os.path.getsize(p) if os.path.isfile(p) else 0)" % json.dumps(remote_path),
                  timeout=timeout)
    for ln in (out or "").splitlines():
        ln = ln.strip()
        if ln.startswith("SZ "):
            try:
                return int(ln.split()[1])
            except Exception:
                pass
    return 0


def fetch_file(n: int, remote_path: str, local_path: str, timeout: float = 300.0, log=None) -> bool:
    """Pull a file from the runtime in base64 chunks (for small files)."""
    import base64

    def say(m):
        if log:
            log(m)

    out = vm_exec(n, (
        "import base64, os\n"
        "p=%s\n"
        "print('B64', base64.b64encode(open(p,'rb').read()).decode('ascii'))\n" % json.dumps(remote_path)
    ), timeout=timeout)
    b64 = ""
    for ln in out.splitlines():
        if ln.startswith("B64 "):
            b64 = ln[4:].strip()
            break
    if not b64:
        say("не удалось скачать %s" % remote_path)
        return False
    data = base64.b64decode(b64)
    os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
    with open(local_path, "wb") as f:
        f.write(data)
    return True


# --------------------------------------------------------------------------- #
# full bring-up
# --------------------------------------------------------------------------- #
BOOTSTRAP_PY = os.path.join(HERE, "colab_bootstrap.py")
SERVER_PY = os.path.join(HERE, "server_streaming.py")
ONNX_PY = os.path.join(HERE, "rvc_onnx.py")
FS_BOOT_PY = os.path.join(HERE, "fs_bootstrap.py")
FS_DIR = os.path.join(WS, "faceswap")
FS_SERVICE_PY = os.path.join(FS_DIR, "fs_service.py")
FS_LOOK_PY = os.path.join(FS_DIR, "dlc_look.py")
FS_BLEND_PY = os.path.join(FS_DIR, "blending.py")
FS_BRIDGE_PY = os.path.join(FS_DIR, "dlc_bridge.py")
FS_DLC_DIR = os.path.join(FS_DIR, "dlc")
# Self-contained Deep-Live-Cam bundle for the Colab T4 runtime.  Built on
# demand (gitignored) from the local sources; the runtime extracts it into
# /content/faceswap/ (see voice/fs_bootstrap.py::ensure_dlc_bundle).
FS_BUNDLE_ZIP = os.path.join(FS_DIR, "dlc_bundle.zip")
# Sidecar files the runtime pulls to detect a changed bundle and whether a
# running fs_service was started with it (fs_bootstrap compares zip size+mtime).
FS_BUNDLE_STAMP = os.path.join(FS_DIR, ".dlc_bundle.stamp")
FS_BUNDLE_APPLIED = os.path.join(FS_DIR, ".dlc_applied.stamp")
FS_BUNDLE_REL = "faceswap/dlc_bundle.zip"
FS_BUNDLE_STAMP_REL = "faceswap/.dlc_bundle.stamp"
FS_BUNDLE_REMOTE = "/content/faceswap/dlc_bundle.zip"
FS_BUNDLE_STAMP_REMOTE = "/content/faceswap/.dlc_bundle.stamp"
_FS_BUNDLE_LOCK = threading.Lock()
_FS_BUNDLE_REQUIRED = (
    "dlc_bridge.py",
    "dlc/__init__.py",
    "dlc/modules/__init__.py",
    "dlc/modules/face_analyser.py",
    "dlc/modules/processors/frame/face_swapper.py",
)


def _fs_bundle_stamp(zip_path: str) -> str:
    """Stamp that changes whenever the zip content changes: size + content hash."""
    import hashlib
    with open(zip_path, "rb") as f:
        h = hashlib.sha256(f.read()).hexdigest()[:16]
    return "%d:%s" % (os.path.getsize(zip_path), h)


def _write_bundle_stamp(zip_path: str) -> str:
    stamp = _fs_bundle_stamp(zip_path)
    try:
        tmp = FS_BUNDLE_STAMP + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(stamp)
        os.replace(tmp, FS_BUNDLE_STAMP)
    except OSError:
        pass
    return stamp
# Legacy voice-pack zip (optional fallback only; the bootstrap pulls base
# models and voice files from the PC static server 19000 instead).
PACK_ZIP = os.path.join(WS, "RVC-Voice-Cloud-Pack.zip")


def _fs_bundle_sources() -> list[tuple[str, str]]:
    """(local_path, archive_name) entries that make up dlc_bundle.zip.

    Archive paths are relative to /content/faceswap/ so the runtime can simply
    unpack the zip into that directory: ``dlc_bridge.py``, ``dlc/__init__.py``,
    ``dlc/LICENSE``, ``dlc/README.md`` (if present) and every ``dlc/modules``
    Python file (``__pycache__`` / ``.pyc`` are never included).
    """
    out: list[tuple[str, str]] = []
    bridge = os.path.join(FS_DIR, "dlc_bridge.py")
    if os.path.isfile(bridge):
        out.append((bridge, "dlc_bridge.py"))
    dlc = os.path.join(FS_DIR, "dlc")
    for rel in ("__init__.py", "LICENSE", "README.md"):
        path = os.path.join(dlc, rel)
        if os.path.isfile(path):
            out.append((path, "dlc/" + rel))
    modules = os.path.join(dlc, "modules")
    if os.path.isdir(modules):
        for root, dirs, files in os.walk(modules):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith("."))
            for fn in sorted(files):
                if not fn.endswith(".py"):
                    continue
                path = os.path.join(root, fn)
                rel = os.path.relpath(path, dlc).replace(os.sep, "/")
                out.append((path, "dlc/" + rel))
    return out


def ensure_fs_bundle(force: bool = False, log=None) -> str | None:
    """Build ``faceswap/dlc_bundle.zip`` on demand and return its path.

    The zip is rebuilt whenever it is missing/corrupt, its file list differs
    from the current sources, or any source file is newer than the zip.  It is
    gitignored and cached under ``faceswap/dlc_bundle.zip``.  Returns ``None``
    (never raises) when the DLC sources are not available (e.g. a checkout
    without ``dlc_bridge.py``/``dlc/``) or the zip cannot be written; callers
    treat the bundle as optional and fall back to the legacy dlc_look path.
    """
    def say(msg: str) -> None:
        if log:
            log(msg)

    with _FS_BUNDLE_LOCK:
        entries = _fs_bundle_sources()
        names = {name for _path, name in entries}
        missing = [req for req in _FS_BUNDLE_REQUIRED if req not in names]
        if missing:
            say("DLC bundle: нет исходников (%s) — пропускаю" % ", ".join(missing))
            return None
        zip_path = FS_BUNDLE_ZIP
        tmp = "%s.%d.tmp" % (zip_path, os.getpid())
        try:
            need = bool(force) or not os.path.isfile(zip_path) or os.path.getsize(zip_path) == 0
            if not need:
                try:
                    with zipfile.ZipFile(zip_path) as zf:
                        znames = set(zf.namelist())
                except Exception:  # noqa: BLE001  (corrupt zip -> rebuild)
                    znames = set()
                if znames != names:
                    need = True
                else:
                    zmt = os.path.getmtime(zip_path)
                    need = any(os.path.getmtime(path) > zmt for path, _name in entries)
            if need:
                os.makedirs(os.path.dirname(zip_path), exist_ok=True)
                with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                    for path, name in entries:
                        zf.write(path, name)
                newest = max(os.path.getmtime(path) for path, _name in entries)
                now = time.time()
                if newest > now:
                    # Tolerate source files with a clock-skewed/future mtime:
                    # the cache must not rebuild on every call.
                    os.utime(tmp, (newest + 0.01, newest + 0.01))
                os.replace(tmp, zip_path)
                say("DLC bundle собран: %s (%d файлов, %d байт)" %
                    (zip_path, len(entries), os.path.getsize(zip_path)))
                _write_bundle_stamp(zip_path)
            elif not os.path.isfile(FS_BUNDLE_STAMP):
                # Zip already current but stamp missing (first run after the
                # stamp mechanism landed): record it so fs_bootstrap can tell
                # whether a running service was started from this bundle.
                _write_bundle_stamp(zip_path)
            return zip_path
        except Exception as exc:  # noqa: BLE001
            say("DLC bundle не собрался: %r" % (exc,))
            try:
                os.remove(tmp)
            except OSError:
                pass
            return None


# Shared-T4 runtime: the face-swap service runs next to the RVC server in the
# SAME runtime/tunnel (auto-detected by server_streaming.py on 127.0.0.1:8766).
FS_RUNTIME_ITEMS = [
    (FS_BOOT_PY, "voice/fs_bootstrap.py", "/content/fs_bootstrap.py"),
    (FS_SERVICE_PY, "faceswap/fs_service.py", "/content/faceswap/fs_service.py"),
    (FS_LOOK_PY, "faceswap/dlc_look.py", "/content/faceswap/dlc_look.py"),
    (FS_BLEND_PY, "faceswap/blending.py", "/content/faceswap/blending.py"),
    (FS_BRIDGE_PY, "faceswap/dlc_bridge.py", "/content/faceswap/dlc_bridge.py"),
]


def _fs_items() -> list[tuple[str, str, str]]:
    """Runtime items for the shared face-swap service that exist locally.

    Includes the DLC bundle zip when it can be built from the local sources;
    the runtime extracts it into /content/faceswap/ before starting fs_service.
    """
    items = [(l, r, d) for l, r, d in FS_RUNTIME_ITEMS if os.path.isfile(l)]
    try:
        bundle = ensure_fs_bundle()
    except Exception:  # noqa: BLE001  (bundle is optional; never break push)
        bundle = None
    if bundle:
        items.append((bundle, FS_BUNDLE_REL, FS_BUNDLE_REMOTE))
        if os.path.isfile(FS_BUNDLE_STAMP):
            items.append((FS_BUNDLE_STAMP, FS_BUNDLE_STAMP_REL, FS_BUNDLE_STAMP_REMOTE))
    return items


def runtime_items() -> list[tuple[str, str, str]]:
    """All files pushed to a shared runtime (RVC server + face-swap service)."""
    return [
        (BOOTSTRAP_PY, "voice/colab_bootstrap.py", "/content/colab_bootstrap.py"),
        (SERVER_PY, "voice/server_streaming.py", "/content/rvc-cloud/server_streaming.py"),
        (ONNX_PY, "voice/rvc_onnx.py", "/content/rvc-cloud/rvc_onnx.py"),
    ] + _fs_items()


def _url_ok(url: str, timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            r.read(16)
        return True
    except Exception:  # noqa: BLE001
        return False


def ensure_file_servers(log=None) -> bool:
    """Start PC static (19000, restricted) and upload (19002) servers if down."""
    def say(m):
        if log:
            log(m)

    # Static server: restricted read-only server rooted at WS.  It serves ONLY
    # the allowlisted runtime files (server scripts, voices, base models,
    # DLC bundle, training data, face-swap models) — never voice/accounts/**
    # (OAuth tokens, keyrings, e-mails), logs, caches or arbitrary files.
    if not _url_ok("http://127.0.0.1:%d/health" % HTTP_PORT):
        say("запускаю файловый сервер %d…" % HTTP_PORT)
        py = sys.executable
        os.makedirs(LOGS, exist_ok=True)
        fout = open(os.path.join(LOGS, "http%d.log" % HTTP_PORT), "a", encoding="utf-8")
        ferr = open(os.path.join(LOGS, "http%d.err" % HTTP_PORT), "a", encoding="utf-8")
        kw = _hidden_kwargs()
        if not IS_WIN:
            kw["start_new_session"] = True
        _popen_hidden([py, os.path.join(HERE, "pc_file_server.py"),
                       "--host", "127.0.0.1", "--port", str(HTTP_PORT),
                       "--root", WS], stdout=fout, stderr=ferr, **kw)
        time.sleep(2)
    # Upload receiver (training voice.zip into <voice>/voices_incoming, training
    # checkpoints into <voice>/train_jobs/<job_id>/ckpt).
    if not _url_ok("http://127.0.0.1:%d/health" % UPLOAD_PORT):
        say("запускаю приёмник загрузок %d…" % UPLOAD_PORT)
        py = sys.executable
        os.makedirs(LOGS, exist_ok=True)
        fout = open(os.path.join(LOGS, "upload%d.log" % UPLOAD_PORT), "a", encoding="utf-8")
        ferr = open(os.path.join(LOGS, "upload%d.err" % UPLOAD_PORT), "a", encoding="utf-8")
        kw = _hidden_kwargs()
        if not IS_WIN:
            kw["start_new_session"] = True
        _popen_hidden([py, os.path.join(HERE, "rvc_upload_server.py"), "--port", str(UPLOAD_PORT),
                       "--dir", os.path.join(HERE, "voices_incoming"),
                       "--jobs-dir", os.environ.get("RVC_TRAIN_JOBS") or os.path.join(HERE, "train_jobs")],
                      stdout=fout, stderr=ferr, **kw)
        time.sleep(1.5)
    return True


def vox_models_ready() -> tuple[bool, list[str]]:
    """(ok, missing) for the local base RVC models (contentvec/rmvpe/mel_basis)."""
    missing = [f for f in BASE_MODEL_FILES
               if not (os.path.isfile(os.path.join(MODELS_DIR, f))
                       and os.path.getsize(os.path.join(MODELS_DIR, f)) > 1000)]
    return (not missing), missing


def boot_voice(voice_id: str = "") -> str:
    """Resolve the voice id used for a bring-up (no hardcoded user voice).

    Priority: explicit `voice_id` (must exist locally) -> env RVC_BOOT_VOICE ->
    registry default (voices.json) -> first valid voice.  Returns "" when the
    library is empty; callers must then show a clear error.
    """
    reg = {}
    try:
        # utf-8-sig tolerates a BOM written by older builds / hand edits.
        with open(os.path.join(VOICES_DIR, "voices.json"), encoding="utf-8-sig") as f:
            reg = json.load(f)
        if not isinstance(reg, dict):
            reg = {}
    except Exception:  # noqa: BLE001
        reg = {}
    valid = []
    try:
        for name in sorted(os.listdir(VOICES_DIR)):
            d = os.path.join(VOICES_DIR, name)
            if os.path.isdir(d) and os.path.isfile(os.path.join(d, "voice.onnx")) \
                    and os.path.isfile(os.path.join(d, "index.npy")):
                valid.append(name)
    except OSError:
        valid = []
    reg_ids = {v.get("id") for v in (reg.get("voices") or []) if isinstance(v, dict)}
    valid = [v for v in valid if v in reg_ids] or valid
    for cand in (voice_id, os.environ.get("RVC_BOOT_VOICE", ""), reg.get("default", "")):
        cand = (cand or "").strip()
        if cand and cand in valid:
            return cand
    return valid[0] if valid else ""


def ensure_voice_ready(voice_id: str = "", log=None) -> tuple[str, str]:
    """Validate local models + voice before a bring-up. Returns (voice, error)."""
    def say(m):
        if log:
            log(m)

    ok_models, missing = vox_models_ready()
    if not ok_models:
        return "", ("не установлены базовые модели RVC (%s). Скачайте их во вкладке «Установка»."
                    % ", ".join(missing))
    vid = boot_voice(voice_id)
    if not vid:
        return "", "нет голосов: установите во вкладке Установка"
    say("голос для Colab: %s" % vid)
    return vid, ""


def vm_has_pack(n: int) -> bool:
    """True when base models are already on the runtime."""
    return all(vm_file_size(n, "/content/cloud-pack/voice/" + f) > 1000 for f in BASE_MODEL_FILES)


def wait_cloud_health(timeout: float = 120.0, port: int = CLOUD_PORT) -> dict | None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        info = vm_health(port)
        if info and info.get("ready"):
            return info
        time.sleep(2)
    return None


def fs_health(port: int = CLOUD_PORT, timeout: float = 6.0) -> dict | None:
    """Face-swap service health through the RVC server's /fs proxy."""
    try:
        req = urllib.request.Request("http://127.0.0.1:%d/fs/health" % port,
                                     headers={"Connection": "close"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def attach_fs(n: int, log=None, timeout: float = 90.0) -> bool:
    """Start the face-swap service in the SAME runtime as the RVC server.

    Best effort: the voice changer must keep working even if the face-swap
    service fails to start.  The service does NOT load the 1.2 GB models here
    (they are pulled/loaded on the first Face Swap job), it only starts the HTTP
    process on 127.0.0.1:8766 which server_streaming.py auto-detects.
    """
    def say(m):
        if log:
            log(m)

    try:
        h = vm_health(CLOUD_PORT)
        if not h or not h.get("ready"):
            return False
        # fs_bootstrap may need to pull the DLC bundle from the PC static server
        # (19000) on a runtime attached earlier / reused fast path.  Best effort:
        # the static server may not be running; fs_bootstrap degrades cleanly.
        try:
            ensure_file_servers(log=say)
            ensure_fs_bundle(log=say)
        except Exception:  # noqa: BLE001
            pass
        if h.get("fs_attached"):
            say("сервис замены лиц уже подключён к общему T4")
            return True
        say("подключаю сервис замены лиц к общему T4 (тот же сервер, без второй T4)…")
        out = vm_exec(n, (
            "import subprocess, sys\n"
            "p='/content/fs_bootstrap.py'\n"
            "r=subprocess.run([sys.executable,'-u',p], capture_output=True, text=True, timeout=180)\n"
            "print((r.stdout or '')[-1500:])\n"
            "print('FSB_RC', r.returncode)\n"
        ), timeout=220, retries=2)
        ok = "FS_STARTED" in (out or "") or "FS_READY" in (out or "")
        if not ok and "FS_NEEDS_MODELS" in (out or ""):
            # fs_service is running but models are not on the runtime yet; it is
            # still attached (the PC backend pulls the models on the first job).
            ok = True
        t0 = time.time()
        while time.time() - t0 < timeout:
            info = fs_health()
            if info and info.get("ok"):
                say("сервис замены лиц подключён: %s" % (", ".join(info.get("providers") or []) or "ok"))
                return True
            if not ok:
                break
            time.sleep(2)
        say("сервис замены лиц не подключился — голос продолжает работать")
        return False
    except Exception as exc:  # noqa: BLE001
        say("сервис замены лиц: ошибка подключения (%r)" % (exc,))
        return False


def bringup(account_hint: int = 0, voice_id: str = "", log=None, best_effort: bool = True,
            exclude: int = 0, parallel: bool = True, should_stop=None) -> dict:
    """Bring up Colab T4 + RVC server + tunnel on any available account natively.

    account_hint: try this account first (0 = natural order).
    exclude: skip this account first (it just failed); it is tried last.
    parallel: try all accounts' `colab new` concurrently and take the first T4
        that comes up (a 503 on all accounts then costs ~90 s instead of
        several minutes of sequential waiting).
    should_stop: optional callable; when it returns True the bring-up aborts.
    Returns {"ok", "account", "url", "voice", "error"}.
    """
    def say(m):
        if log:
            log(m)

    def stopped() -> bool:
        try:
            return bool(should_stop and should_stop())
        except Exception:  # noqa: BLE001
            return False

    # Generic voice resolution: never a hardcoded user voice.  The boot voice
    # is the registry default (voices.json) / RVC_BOOT_VOICE / first valid one.
    vid, verr = ensure_voice_ready(voice_id, log=say)
    if verr:
        say("[!] " + verr)
        return {"ok": False, "error": verr, "account": 0, "url": "", "stage": "local"}
    voice_id = vid

    ensure_file_servers(log=say)
    order = account_order(exclude)
    if account_hint and account_hint in order:
        order.remove(account_hint)
        order.insert(0, account_hint)
    if not order:
        return {"ok": False, "error": "Нет подключённых Google-аккаунтов. Нажми «Добавить Google-аккаунт».",
                "account": 0, "url": ""}
    say("Аккаунты для перебора: %s" % ", ".join(str(x) for x in order))
    last_err = ""
    # Fast path: if any account already has a live T4 session, reuse it at once
    # (no waiting for the other accounts' colab new calls).
    reuse: list[int] = []
    for n in order:
        try:
            if session_status(n, SESSION) == "t4":
                reuse.append(n)
        except Exception:  # noqa: BLE001
            continue
    if reuse:
        say("уже есть T4 на аккаунте %s — использую без пересоздания" % ", ".join(str(x) for x in reuse))
        order = reuse + [x for x in order if x not in reuse]
        parallel = False
    if parallel and len(order) > 1:
        import concurrent.futures as cf

        done_evt = threading.Event()
        winner: dict = {}
        created: list[int] = []
        created_lock = threading.Lock()
        winner_lock = threading.Lock()

        def attempt(n: int):
            if done_evt.is_set() or stopped():
                return None
            email = email_for(n)
            say("--- аккаунт %d (%s) ---" % (n, email or "?"))
            ok, why = ensure_t4(n, SESSION, attempts=1, log=say)
            if not ok:
                mark_failed(n, 180)
                say("аккаунт %d: нет свободной T4 (%s)" % (n, why))
                return None
            with created_lock:
                created.append(n)
            with winner_lock:
                if "n" not in winner:
                    winner["n"] = n
                    done_evt.set()
                    return n
            # Another account already won: release this extra T4 immediately so
            # we do not hold multiple free-tier runtimes.
            try:
                stop_session(n, SESSION)
                say("аккаунт %d: лишняя T4 освобождена" % n)
            except Exception:  # noqa: BLE001
                pass
            return None

        pool = cf.ThreadPoolExecutor(max_workers=min(len(order), 5))
        futs = {pool.submit(attempt, n): n for n in order}
        try:
            for fut in cf.as_completed(futs, timeout=150):
                if stopped():
                    break
                try:
                    got = fut.result()
                except Exception:  # noqa: BLE001
                    got = None
                if got:
                    break
        except cf.TimeoutError:
            pass
        finally:
            if stopped():
                done_evt.set()
                pool.shutdown(wait=False, cancel_futures=True)
                return {"ok": False, "error": "остановлено", "account": 0, "url": ""}
            done_evt.set()
            pool.shutdown(wait=True, cancel_futures=True)
            # stop any extra T4 that finished after the winner was chosen
            win = winner.get("n", 0)
            with created_lock:
                losers = [x for x in created if x != win]
            for x in losers:
                try:
                    if session_status(x, SESSION) == "t4":
                        stop_session(x, SESSION)
                        say("аккаунт %d: лишняя T4 освобождена" % x)
                except Exception:  # noqa: BLE001
                    pass
        if "n" not in winner:
            return {"ok": False, "error": "нет свободной T4 ни на одном аккаунте (503)",
                    "account": 0, "url": ""}
        order = [winner["n"]]
        say("T4 получена на аккаунте %d; остальные освобождены" % winner["n"])

    for n in order:
        if stopped():
            return {"ok": False, "error": "остановлено", "account": 0, "url": ""}
        email = email_for(n)
        say("--- аккаунт %d (%s) ---" % (n, email or "?"))
        had_t4 = n in reuse
        ok, why = ensure_t4(n, SESSION, attempts=(1 if parallel else 3), log=say)
        if not ok:
            last_err = "аккаунт %d: нет свободной T4 (%s)" % (n, why)
            if why == "no T4 capacity":
                mark_failed(n, 180)
            say(last_err + " — пробую следующий")
            continue
        if not ensure_tunnel(n, CLOUD_PORT, SESSION, log=say):
            # The T4 is fine; the tunnel is local transport. Retry once, never
            # mark the account failed for it (that caused false "503" fallbacks).
            say("аккаунт %d: туннель не поднялся — повторяю" % n)
            if not ensure_tunnel(n, CLOUD_PORT, SESSION, log=say):
                last_err = "аккаунт %d: T4 получена, но не удалось открыть туннель 127.0.0.1:%d" % (n, CLOUD_PORT)
                say(last_err)
                # A live T4 is held: never create another T4 for a local
                # transport failure. Report the stage; retry reuses this T4.
                return {"ok": False, "account": n, "url": "", "stage": "tunnel", "error": last_err}
        if stopped():
            return {"ok": False, "error": "остановлено", "account": 0, "url": ""}
        # is a server already running with the right voice?
        info = vm_health(CLOUD_PORT)
        if info and info.get("ready"):
            cur = info.get("voice") or ""
            say("сервер уже работает (голос: %s)" % cur)
            if voice_id and voice_id != cur:
                if not switch_voice(n, voice_id, log=say):
                    say("не удалось переключить на голос %s — остаюсь на %s" % (voice_id, cur))
            try:
                attach_fs(n, log=say)
            except Exception:  # noqa: BLE001
                pass
            set_active(n)
            clear_failed(n)
            final = vm_health(CLOUD_PORT) or info
            return {"ok": True, "account": n, "url": "http://127.0.0.1:%d" % CLOUD_PORT,
                    "voice": final.get("voice", cur), "error": ""}
        say("готовлю рантайм: загружаю скрипты и запускаю сервер (1–3 мин)…")
        # --- push scripts: up to 2 outer rounds; _push_runtime itself verifies
        # each file by size, retries and falls back to pull-from-PC (19000).
        push_ok = _push_runtime(n, voice_id, log=say)
        if not push_ok and vm_health(CLOUD_PORT):
            say("скрипты не подтверждены, но сервер уже отвечает на /health")
            push_ok = True
        if not push_ok:
            detail = _runtime_scripts_report(n)
            last_err = "аккаунт %d: T4 получена, но не удалось загрузить скрипты на рантайм" % n
            if detail:
                last_err += ": " + detail
            say(last_err)
            # T4 is alive and healthy — do NOT mark_failed and do NOT request
            # another T4. Report the transport stage so the UI shows the truth.
            return {"ok": False, "account": n, "url": "", "stage": "push", "error": last_err}
        # --- bootstrap (tolerates a lost reply by checking /health)
        boot_ok = _bootstrap(n, voice_id, log=say)
        if not boot_ok and vm_health(CLOUD_PORT):
            boot_ok = True
        if not boot_ok:
            last_err = "аккаунт %d: T4 получена, скрипты загружены, но сервер не запустился" % n
            say(last_err)
            return {"ok": False, "account": n, "url": "", "stage": "bootstrap", "error": last_err}
        info = wait_cloud_health(90)
        if not info:
            last_err = "аккаунт %d: сервер запущен, но не отвечает на /health через туннель" % n
            say(last_err)
            return {"ok": False, "account": n, "url": "", "stage": "health", "error": last_err}
        cur = info.get("voice") or ""
        if voice_id and voice_id != cur:
            if not switch_voice(n, voice_id, log=say):
                say("не удалось переключить на голос %s — остаюсь на %s" % (voice_id, cur))
        # Shared T4: attach the face-swap service to the same runtime (best effort;
        # a failure here must never break the voice changer).
        try:
            attach_fs(n, log=say)
        except Exception:  # noqa: BLE001
            pass
        set_active(n)
        clear_failed(n)
        final = vm_health(CLOUD_PORT) or info
        say("ГОТОВО: аккаунт %d, голос %s" % (n, final.get("voice")))
        return {"ok": True, "account": n, "url": "http://127.0.0.1:%d" % CLOUD_PORT,
                "voice": final.get("voice", voice_id), "error": ""}
    return {"ok": False, "error": last_err or "не удалось поднять Colab T4 ни на одном аккаунте",
            "account": 0, "url": ""}


def _runtime_scripts_report(n: int) -> str:
    """Short diagnostic: which runtime scripts are missing/short (for error text)."""
    try:
        # The DLC bundle zip is optional (legacy dlc_look still works without
        # it), so it is not reported as a missing mandatory script.
        want = {dst: os.path.getsize(local) for local, _rel, dst in runtime_items()
                if dst not in (FS_BUNDLE_REMOTE, FS_BUNDLE_STAMP_REMOTE)}
    except OSError:
        return ""
    script = (
        "import os\n"
        "want = %s\n"
        "bad = []\n"
        "for p, sz in want.items():\n"
        "    got = os.path.getsize(p) if os.path.isfile(p) else -1\n"
        "    if got != sz:\n"
        "        bad.append(os.path.basename(p) + '=' + str(got) + '/' + str(sz))\n"
        "print('SCRIPTS_BAD ' + ', '.join(bad) if bad else 'SCRIPTS_OK')\n" % json.dumps(want)
    )
    out = vm_exec(n, script, timeout=45, retries=3)
    for ln in (out or "").splitlines():
        if ln.startswith("SCRIPTS_BAD "):
            return ln[len("SCRIPTS_BAD "):][:200]
    if "SCRIPTS_OK" in (out or ""):
        return "все файлы на месте (потерян только ответ exec)"
    return ""


def _push_runtime(n: int, voice_id: str, log=None) -> bool:
    """Put the server scripts (+ voice pack if absent) on the runtime.

    Robust against the 05:31 failure mode: base64-over-exec can lose the reply
    (empty output) even when the kernel ran the code.  Every script is verified
    by size on the runtime; a failed push is retried and falls back to the
    runtime pulling the file from this PC's static server (19000) over the
    reverse SSH forward.
    """
    def say(m):
        if log:
            log(m)

    items = runtime_items()
    # The DLC bundle zip (+ its stamp) is optional: if it cannot be pushed or
    # pulled, the legacy dlc_look path is used and fs_service still starts.
    optional_dsts = (FS_BUNDLE_REMOTE, FS_BUNDLE_STAMP_REMOTE)
    mandatory = [it for it in items if it[2] not in optional_dsts]
    optional = [it for it in items if it[2] in optional_dsts]

    def missing() -> tuple[list[tuple[str, str, str]], bool]:
        """(missing items, confirmed).  confirmed=False means the runtime did
        not give a usable answer (lost/empty reply) — never treat that as
        'scripts are present'."""
        want = {dst: os.path.getsize(local) for local, _rel, dst in mandatory}
        script = (
            "import os\n"
            "want = %s\n"
            "bad = []\n"
            "for p, sz in want.items():\n"
            "    if not os.path.isfile(p) or os.path.getsize(p) != sz:\n"
            "        bad.append(p)\n"
            "print('SCRIPTS_OK' if not bad else 'SCRIPTS_MISSING ' + ','.join(bad))\n" % json.dumps(want)
        )
        out = vm_exec(n, script, timeout=45, retries=4)
        if "SCRIPTS_OK" in out:
            return [], True
        if "SCRIPTS_MISSING" in out:
            return [(local, rel, dst) for local, rel, dst in mandatory if dst in out], True
        # unknown/empty answer: re-check once (never assume success on silence)
        out = vm_exec(n, script, timeout=45, retries=4)
        if "SCRIPTS_OK" in out:
            return [], True
        if "SCRIPTS_MISSING" in out:
            return [(local, rel, dst) for local, rel, dst in mandatory if dst in out], True
        # cannot confirm: report everything as needing a push
        return list(mandatory), False

    def push_optional() -> None:
        """Best-effort upload of the DLC bundle (pull from PC 19000 preferred)."""
        for local, rel, dst in optional:
            try:
                if remote_matches(n, dst, os.path.getsize(local)):
                    continue
                if pull_from_pc(n, rel, dst, log=say) and remote_matches(n, dst, os.path.getsize(local)):
                    say("DLC bundle на рантайме (pull с ПК, %d байт)" % os.path.getsize(local))
                    continue
                if push_file(n, local, dst, log=say):
                    continue
                say("WARN: DLC bundle не загружен на рантайм — сервис стартует в legacy-режиме (dlc_look)")
            except Exception as exc:  # noqa: BLE001
                say("WARN: DLC bundle не загружен (%r) — legacy-режим dlc_look" % (exc,))

    for rnd in range(1, 4):
        miss, confirmed = missing()
        if confirmed and not miss:
            say("скрипты сервера на рантайме (проверено)")
            break
        say("загружаю скрипты на рантайм: %s (раунд %d/3%s)" %
            (", ".join(os.path.basename(m[0]) for m in miss), rnd,
             "" if confirmed else ", ответ не подтверждён"))
        for local, rel, dst in miss:
            if push_file(n, local, dst, log=say):
                continue
            # push_file already tried pull_from_pc; ask explicitly once more and
            # let the round-level verification decide.
            say("push %s не удался — пробую pull с ПК (19000)" % os.path.basename(local))
            pull_from_pc(n, rel, dst, log=say)
        miss2, confirmed2 = missing()
        if confirmed2 and not miss2:
            break
        if not confirmed2:
            say("не удалось подтвердить наличие скриптов на рантайме (ответ exec не получен)")
            return False
        if rnd < 3:
            time.sleep(2)
    else:
        miss, _confirmed = missing()
        if miss:
            say("НЕ загружены на рантайм: %s" % ", ".join(os.path.basename(m[0]) for m in miss))
            return False

    # Optional DLC bundle: on the first round (or when missing) so fs_bootstrap
    # can extract dlc_bridge.py + dlc/modules/** into /content/faceswap/.
    push_optional()

    # Base models + voice files are pulled directly by colab_bootstrap.py from
    # this PC's static server (19000) over the reverse SSH forward.  Nothing
    # large is pushed through colab exec and no voice-pack zip is required.
    say("скрипты на рантайме; базовые модели и голос бутстрап скачает с ПК (19000)")
    return True


def _bootstrap(n: int, voice_id: str, log=None) -> bool:
    """Run colab_bootstrap.py on the runtime; tolerate lost exec replies."""
    def say(m):
        if log:
            log(m)

    say("бутстрап: установка зависимостей, загрузка моделей/голоса с ПК, запуск сервера…")
    code = (
        "import os, runpy\n"
        "os.environ['RVC_BOOT_VOICE'] = %s\n"
        "runpy.run_path('/content/colab_bootstrap.py', run_name='__main__')\n" % json.dumps(voice_id)
    )
    last = ""
    for attempt in range(1, 4):
        out = vm_exec(n, code, timeout=900, retries=2)
        last = out or ""
        if "READY" in last:
            say("бутстрап завершён")
            return True
        # The reply may have been lost after the server actually came up:
        # check /health through the tunnel before declaring failure.
        if vm_health(CLOUD_PORT):
            say("бутстрап: ответ потерян, но сервер отвечает на /health")
            return True
        if "NO GPU" in last or "server not ready" in last or "zip size mismatch" in last \
                or "base models missing" in last or "voice files missing" in last:
            break  # deterministic failure, retrying the same thing will not help
        say("бутстрап: пустой/сетевой ответ (попытка %d/3), повтор" % attempt)
        time.sleep(4)
    say("бутстрап не завершился: %s" % (last.strip()[-300:] or "пустой ответ"))
    return False


def _switch_timeout() -> float:
    """Bounded POST /voice timeout for Colab voice switches (RVC_SWITCH_TIMEOUT)."""
    try:
        v = float(os.environ.get("RVC_SWITCH_TIMEOUT", "45") or 45)
    except (TypeError, ValueError):
        v = 45.0
    return max(5.0, min(180.0, v))


def _cloud_sync_timeout() -> float:
    """Bounded file sync timeout for a voice pull from the PC (RVC_CLOUD_SYNC_TIMEOUT)."""
    try:
        v = float(os.environ.get("RVC_CLOUD_SYNC_TIMEOUT", "180") or 180)
    except (TypeError, ValueError):
        v = 180.0
    return max(30.0, min(600.0, v))


def switch_voice(n: int, voice_id: str, log=None) -> bool:
    """Pull voices/<id>/ files from PC (19000) into /content/voices/<id>/ and POST /voice.

    Bounded like ``train_manager.sync_and_switch_voice``: fast path when the
    server already serves the voice, sync with a capped vm_exec, POST /voice
    with RVC_SWITCH_TIMEOUT (45 s) and at most one retry, then verify via
    /health so a lost reply does not report a false failure.
    """
    def say(m):
        if log:
            log(m)

    if not voice_id:
        return False
    # Fast path: already serving this voice and not reloading -> nothing to do.
    info0 = vm_health(CLOUD_PORT)
    if info0 and info0.get("ready") and info0.get("voice") == voice_id \
            and not info0.get("switching"):
        say("сервер уже на голосе '%s'" % voice_id)
        return True
    say("синхронизирую голос '%s' на Colab…" % voice_id)
    # sizes of local files (only those that exist)
    files = {}
    vdir = os.path.join(VOICES_DIR, voice_id)
    for fn in VOICE_FILES:
        p = os.path.join(vdir, fn)
        if os.path.isfile(p):
            files[fn] = os.path.getsize(p)
    if "voice.onnx" not in files:
        say("локально нет голоса '%s'" % voice_id)
        return False
    script = (
        "import json, os, urllib.parse, urllib.request\n"
        "vid = %s\n"
        "files = %s\n"
        "d = '/content/voices/' + vid\n"
        "os.makedirs(d, exist_ok=True)\n"
        "base = 'http://127.0.0.1:%d/voice/voices/' + urllib.parse.quote(vid) + '/'\n"
        "for fn, want in files.items():\n"
        "    dst = os.path.join(d, fn)\n"
        "    if os.path.isfile(dst) and os.path.getsize(dst) == want:\n"
        "        print('SKIP', fn); continue\n"
        "    tmp = dst + '.part'\n"
        "    with urllib.request.urlopen(base + fn, timeout=120) as r, open(tmp, 'wb') as f:\n"
        "        while True:\n"
        "            b = r.read(1 << 20)\n"
        "            if not b: break\n"
        "            f.write(b)\n"
        "    if os.path.getsize(tmp) != want:\n"
        "        raise SystemExit('size mismatch for ' + fn)\n"
        "    os.replace(tmp, dst)\n"
        "    print('GOT', fn, want)\n"
        "print('SYNCED', vid)\n" % (json.dumps(voice_id), json.dumps(files), HTTP_PORT)
    )
    out = vm_exec(n, script, timeout=_cloud_sync_timeout(), retries=2)
    if "SYNCED" not in out:
        say("синхронизация не удалась: %s" % out.strip()[-200:])
        return False
    import urllib.parse
    url = "http://127.0.0.1:%d/voice?id=%s" % (CLOUD_PORT, urllib.parse.quote(voice_id))
    timeout = _switch_timeout()
    for attempt in range(1, 3):  # one retry on timeout/connection problems
        t0 = time.time()
        try:
            req = urllib.request.Request(url, method="POST", data=b"",
                                         headers={"Connection": "close"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                resp = json.loads(r.read().decode("utf-8", "replace"))
            dt = time.time() - t0
            if not resp.get("ok"):
                say("сервер не переключил голос: %s" % (resp.get("error") or resp))
                return False
            say("сервер переключён на '%s' (%.1f с)" % (voice_id, dt))
            # Verify through /health (a lost exec reply must not look like failure).
            t1 = time.time()
            while time.time() - t1 < max(5.0, min(15.0, timeout)):
                h = vm_health(CLOUD_PORT)
                if h and h.get("ready") and h.get("voice") == voice_id \
                        and not h.get("switching"):
                    return True
                time.sleep(0.5)
            say("сервер ответил ok, но /health не подтвердил голос %s" % voice_id)
            return True  # POST said ok; the server may still be converging
        except Exception as e:  # noqa: BLE001
            if attempt == 2:
                say("POST /voice не удался: %r" % (e,))
                return False
            say("POST /voice не удался (%r) — повторяю…" % (e,))
            time.sleep(2)
    return False


# --------------------------------------------------------------------------- #
# native training transport (engine setup + runner on the T4 runtime)
# --------------------------------------------------------------------------- #
TRAIN_DIR = os.path.join(HERE, "train")


def _push_train_files(n: int, with_setup: bool, log=None) -> bool:
    """Put train_common/train_runner (+setup & tools) into /content/train.

    Files are pulled by the runtime from this PC's static server (19000) over
    the reverse SSH forward.  After the pulls a single verification call checks
    every file's size, so a flaky colab-exec response (which may lose the
    output even though the pull succeeded) does not fail the run.
    """
    def say(m):
        if log:
            log(m)

    items = [
        ("voice/train/train_common.py", "/content/train/train_common.py"),
        ("voice/train/train_runner.py", "/content/train/train_runner.py"),
    ]
    if with_setup:
        items.append(("voice/train/train_setup.py", "/content/train/train_setup.py"))
        for fn in ("standard_train.py", "onnx_export.py", "applio_patches.py"):
            items.append(("voice/train/" + fn, "/content/train/tools/" + fn))
    for rel, dst in items:
        pull_from_pc(n, rel, dst, log=say)
    # verification (authoritative)
    want = {}
    for rel, dst in items:
        p = os.path.join(WS, rel.replace("/", os.sep))
        want[dst] = os.path.getsize(p) if os.path.isfile(p) else 0
    script = (
        "import os\n"
        "want = %s\n"
        "bad = []\n"
        "for p, sz in want.items():\n"
        "    if not os.path.isfile(p) or os.path.getsize(p) != sz:\n"
        "        bad.append((p, os.path.getsize(p) if os.path.isfile(p) else -1, sz))\n"
        "print('TRAINFILES_OK' if not bad else 'TRAINFILES_BAD ' + repr(bad))\n" % json.dumps(want)
    )
    for attempt in range(1, 4):
        out = vm_exec(n, script, timeout=40, retries=2)
        if "TRAINFILES_OK" in out:
            say("файлы тренера на рантайме (проверено)")
            return True
        if "TRAINFILES_BAD" in out:
            say("не все файлы тренера на рантайме: %s" % out.strip().splitlines()[-2][:220])
            # one more pull round for missing files
            for rel, dst in items:
                if dst in out:
                    pull_from_pc(n, rel, dst, log=say)
            break
        time.sleep(3)
    return False


def _engine_installed(n: int) -> bool:
    out = vm_exec(n, (
        "import os\n"
        "e='/content/train/engine'\n"
        "ok=os.path.isfile(e+'/installed.json') and os.path.isfile(e+'/venv/bin/python')\n"
        "t=e+'/applio/rvc/models/pretraineds/custom/TITAN_Medium_recommended_for_speech'\n"
        "for nm,sz in (('G-f048k-TITAN-Medium.pth',452338845),('D-f048k-TITAN-Medium.pth',857126469)):\n"
        "    p=os.path.join(t,nm)\n"
        "    if not (os.path.isfile(p) and os.path.getsize(p)==sz): ok=False\n"
        "print('INSTALLED' if ok else 'NOT_INSTALLED')\n"
    ), timeout=60)
    return any(ln.strip() == "INSTALLED" for ln in out.splitlines())


def train_setup(n: int, job_id: str = "", log=None, timeout: float = 1800.0) -> tuple[bool, str]:
    """Install/verify the training engine on the runtime. Returns (ok, label)."""
    def say(m):
        if log:
            log(m)

    ensure_file_servers(log=say)
    ok_tun = ensure_tunnel(n, CLOUD_PORT, SESSION, log=say)
    if not ok_tun:
        return False, "нет туннеля к Colab — сначала запусти голос (кнопка «Запустить голос»)"
    if _engine_installed(n):
        say("движок обучения уже установлен на этом рантайме")
        return True, "Engine already installed"
    say("готовлю движок обучения на T4 (Applio + PyTorch + TITAN, 5–10 мин)…")
    if not _push_train_files(n, True, log=say):
        return False, "не удалось загрузить файлы тренера на рантайм"
    out = vm_exec(n, (
        "import os, subprocess\n"
        "os.makedirs('/content/train/engine', exist_ok=True)\n"
        "open('/content/train/engine/setup.out','w').close()\n"
        "p=subprocess.Popen(['nohup','python3','-u','/content/train/train_setup.py'],"
        "stdout=open('/content/train/engine/setup.out','w'),stderr=subprocess.STDOUT,"
        "stdin=subprocess.DEVNULL,start_new_session=True,cwd='/content/train')\n"
        "print('SETUP_PID', p.pid)\n"
    ), timeout=25, retries=4)
    if "SETUP_PID" not in out:
        say("не удалось запустить setup: %s" % out.strip()[-200:])
        return False, "не удалось запустить установку движка"
    t0 = time.time()
    last = ""
    while time.time() - t0 < timeout:
        time.sleep(8)
        out = vm_exec(n, (
            "import json, os\n"
            "e='/content/train/engine'\n"
            "try: d=json.load(open(e+'/setup.json'))\n"
            "except Exception: d={'state':'installing','label':'Запуск установки'}\n"
            "print('SETUP', json.dumps(d, ensure_ascii=False))\n"
        ), timeout=60, retries=2)
        line = next((l for l in out.splitlines() if l.startswith("SETUP ")), "")
        if not line:
            continue
        try:
            d = json.loads(line[6:])
        except Exception:
            continue
        st = str(d.get("state") or "")
        lbl = str(d.get("label") or "")
        if lbl != last:
            last = lbl
            say("setup: %s" % lbl)
        if st == "done":
            say("движок обучения готов (%.0f c)" % (time.time() - t0))
            return True, lbl or "Engine ready"
        if st == "failed":
            say("установка движка не удалась: %s" % (d.get("error") or lbl))
            return False, str(d.get("error") or lbl or "setup failed")
    return False, "таймаут установки движка (%d c)" % int(timeout)


def train_start(n: int, job_id: str, voice_id: str, run_name: str, voice_name: str,
                epochs: int, batch: int, log=None) -> tuple[bool, str]:
    """Push runner and start training detached for the job."""
    def say(m):
        if log:
            log(m)

    ensure_file_servers(log=say)
    if not ensure_tunnel(n, CLOUD_PORT, SESSION, log=say):
        return False, "нет туннеля к Colab"
    if not _engine_installed(n):
        return False, "движок обучения не установлен"
    if not _push_train_files(n, True, log=say):
        return False, "не удалось загрузить файлы тренера"
    argv = {
        "job": job_id, "voice": voice_id, "name": run_name, "vname": voice_name,
        "epochs": int(epochs), "batch": int(batch),
        "manifest": "http://127.0.0.1:%d/voice/train_jobs/%s/dataset_manifest.json" % (HTTP_PORT, job_id),
        "data": "http://127.0.0.1:%d/voice/train_jobs/%s/dataset" % (HTTP_PORT, job_id),
        "upload": "http://127.0.0.1:%d/upload" % UPLOAD_PORT,
        # PC endpoints for cross-machine checkpoint resume: pull at start from the
        # static server (19000), push the latest set to the receiver (19002).
        "pc": "http://127.0.0.1:%d" % HTTP_PORT,
        "ckpt": "http://127.0.0.1:%d" % UPLOAD_PORT,
    }
    out = vm_exec(n, (
        "import json, os, subprocess, time\n"
        "a = %s\n"
        "jobdir = '/content/train/jobs/' + a['job']\n"
        "os.makedirs(jobdir, exist_ok=True)\n"
        "try: os.remove(jobdir + '/cancel')\n"
        "except OSError: pass\n"
        "# idempotent: if a live runner already serves this job, report it instead of launching a second one\n"
        "live = None\n"
        "try: live = int(open(jobdir + '/train.pid').read().strip())\n"
        "except Exception: live = None\n"
        "if live:\n"
        "    try: os.kill(live, 0)\n"
        "    except Exception: live = None\n"
        "if live:\n"
        "    print('TRAIN_PID', live, 'alive True (already running)')\n"
        "else:\n"
        "    cmd = ['python3','-u','/content/train/train_runner.py','--job-id',a['job'],'--voice-id',a['voice'],"
        "'--name',a['name'],'--voice-name',a['vname'],'--epochs',str(a['epochs']),'--batch',str(a['batch']),"
        "'--manifest-url',a['manifest'],'--dataset-base-url',a['data'],'--upload-url',a['upload'],"
        "'--pc-url',a['pc'],'--ckpt-url',a['ckpt'],'--ckpt-interval','90',"
        "'--engine','/content/train/engine','--jobs','/content/train/jobs']\n"
        "    open(jobdir + '/runner.out','w').close()\n"
        "    p = subprocess.Popen(['nohup'] + cmd, stdout=open(jobdir + '/runner.out','w'), stderr=subprocess.STDOUT,"
        "stdin=subprocess.DEVNULL, start_new_session=True, cwd='/content/train')\n"
        "    time.sleep(2)\n"
        "    print('TRAIN_PID', p.pid, 'alive', p.poll() is None)\n"
        "    if p.poll() is not None:\n"
        "        try: print(open(jobdir + '/runner.out', errors='replace').read()[-600:])\n"
        "        except Exception: pass\n" % json.dumps(argv)
    ), timeout=60, retries=2)
    if "TRAIN_PID" in out:
        if "alive False" in out:
            say("тренер сразу завершился: %s" % out.strip()[-300:])
            return False, "тренер сразу завершился"
        say("обучение запущено")
        return True, "started"
    say("не удалось запустить обучение: %s" % out.strip()[-200:])
    return False, "не удалось запустить обучение"


def train_status(n: int, job_id: str) -> dict | None:
    """One progress poll: returns the progress.json dict (+log_tail)."""
    out = vm_exec(n, (
        "import json, os\n"
        "job = %s\n"
        "d = '/content/train/jobs/' + job\n"
        "p = os.path.join(d, 'progress.json')\n"
        "prog = None\n"
        "try: prog = json.load(open(p, encoding='utf-8'))\n"
        "except Exception: prog = None\n"
        "pid = None\n"
        "try: pid = int(open(os.path.join(d, 'train.pid')).read().strip())\n"
        "except Exception: pid = None\n"
        "alive = False\n"
        "if pid:\n"
        "    try: os.kill(pid, 0); alive = True\n"
        "    except Exception: alive = False\n"
        "tail = []\n"
        "tp = os.path.join(d, 'train.log')\n"
        "if os.path.isfile(tp):\n"
        "    with open(tp, 'rb') as f:\n"
        "        f.seek(0, os.SEEK_END); sz = f.tell(); f.seek(max(0, sz - 12000))\n"
        "        data = f.read().decode('utf-8', 'replace')\n"
        "    tail = [l.strip()[:400] for l in data.splitlines() if l.strip()][-12:]\n"
        "if prog is None and not alive:\n"
        "    print('TRAIN_PROGRESS ' + json.dumps({'state': 'missing', 'job_id': job}))\n"
        "else:\n"
        "    if prog is None:\n"
        "        prog = {'job_id': job, 'state': 'starting', 'label': 'Запуск', 'step': 1, 'steps': 5}\n"
        "    prog['job_id'] = job; prog['alive'] = bool(alive)\n"
        "    if pid: prog['pid'] = pid\n"
        "    prog['log_tail'] = tail or list(prog.get('log_tail') or [])\n"
        "    print('TRAIN_PROGRESS ' + json.dumps(prog, ensure_ascii=False))\n" % json.dumps(job_id)
    ), timeout=60, retries=2)
    for ln in reversed(out.splitlines()):
        i = ln.find("TRAIN_PROGRESS ")
        if i >= 0:
            try:
                return json.loads(ln[i + len("TRAIN_PROGRESS "):])
            except Exception:
                pass
    return None


def train_cancel(n: int, job_id: str, run_name: str = "", log=None) -> tuple[bool, str]:
    """Kill the job's runner + trainer on the runtime and mark it cancelled."""
    def say(m):
        if log:
            log(m)

    out = vm_exec(n, (
        "import json, os, signal, time\n"
        "job = %s\n"
        "rname = %s\n"
        "d = '/content/train/jobs/' + job\n"
        "try: open(os.path.join(d, 'cancel'), 'w').write('1')\n"
        "except Exception: pass\n"
        "pids = set()\n"
        "try: pids.add(int(open(os.path.join(d, 'train.pid')).read().strip()))\n"
        "except Exception: pass\n"
        "for ent in os.listdir('/proc'):\n"
        "    if not ent.isdigit(): continue\n"
        "    try: cl = open('/proc/' + ent + '/cmdline', 'rb').read().decode('utf-8', 'replace')\n"
        "    except Exception: continue\n"
        "    if 'train_runner.py' in cl and ('--job-id\\x00' + job + '\\x00') in cl: pids.add(int(ent))\n"
        "    if 'standard_train.py' in cl and rname and ('\\x00' + rname + '\\x00') in cl: pids.add(int(ent))\n"
        "pids.discard(os.getpid())\n"
        "for pid in pids:\n"
        "    try: os.killpg(os.getpgid(pid), signal.SIGTERM)\n"
        "    except Exception:\n"
        "        try: os.kill(pid, signal.SIGTERM)\n"
        "        except Exception: pass\n"
        "time.sleep(3)\n"
        "still = []\n"
        "for pid in pids:\n"
        "    try: os.kill(pid, 0); still.append(pid)\n"
        "    except Exception: pass\n"
        "for pid in still:\n"
        "    try: os.killpg(os.getpgid(pid), signal.SIGKILL)\n"
        "    except Exception:\n"
        "        try: os.kill(pid, signal.SIGKILL)\n"
        "        except Exception: pass\n"
        "time.sleep(1)\n"
        "pp = os.path.join(d, 'progress.json')\n"
        "try: prog = json.load(open(pp, encoding='utf-8'))\n"
        "except Exception: prog = {'job_id': job}\n"
        "if str(prog.get('state') or '') not in ('done', 'done_upload_failed', 'failed'):\n"
        "    prog.update({'state': 'cancelled', 'label': 'Отменено', 'error': 'cancelled', 'updated': time.time(), 'alive': False})\n"
        "    tmp = pp + '.tmp'\n"
        "    with open(tmp, 'w', encoding='utf-8') as f:\n"
        "        json.dump(prog, f, ensure_ascii=False, indent=2)\n"
        "    os.replace(tmp, pp)\n"
        "print('CANCELLED', json.dumps(list(pids)))\n" % (json.dumps(job_id), json.dumps(run_name or ""))
    ), timeout=120, retries=2)
    if "CANCELLED" in out:
        say("обучение отменено")
        return True, "cancelled"
    return False, "не удалось отменить"


def train_upload(n: int, job_id: str, voice_id: str, log=None) -> tuple[bool, str]:
    """Re-upload the finished voice.zip to the PC receiver (19002)."""
    def say(m):
        if log:
            log(m)

    out = vm_exec(n, (
        "import json, os, subprocess, time\n"
        "d = '/content/train/jobs/' + %s\n"
        "z = os.path.join(d, 'voice.zip')\n"
        "if not os.path.isfile(z):\n"
        "    print('UPLOAD_FAIL no voice.zip')\n"
        "else:\n"
        "    url = 'http://127.0.0.1:%d/upload?name=' + %s + '.zip'\n"
        "    ok = False\n"
        "    for k in range(1, 4):\n"
        "        r = subprocess.run(['curl','-sS','-m','300','-X','POST','--data-binary','@' + z, url], capture_output=True, text=True)\n"
        "        try: obj = json.loads((r.stdout or '').strip())\n"
        "        except Exception: obj = None\n"
        "        if r.returncode == 0 and isinstance(obj, dict) and obj.get('ok'):\n"
        "            ok = True; break\n"
        "        time.sleep(3 * k)\n"
        "    if ok:\n"
        "        pp = os.path.join(d, 'progress.json')\n"
        "        try:\n"
        "            prog = json.load(open(pp, encoding='utf-8'))\n"
        "            if str(prog.get('state')) in ('done_upload_failed', 'uploading'):\n"
        "                prog.update({'state': 'done', 'label': 'Готово', 'error': '', 'updated': time.time()})\n"
        "                tmp = pp + '.tmp'\n"
        "                with open(tmp, 'w', encoding='utf-8') as f: json.dump(prog, f, ensure_ascii=False, indent=2)\n"
        "                os.replace(tmp, pp)\n"
        "        except Exception: pass\n"
        "        print('UPLOAD_OK', %s)\n"
        "    else:\n"
        "        print('UPLOAD_FAIL', (r.stderr or '')[:200])\n"
        % (json.dumps(job_id), UPLOAD_PORT, json.dumps(voice_id), json.dumps(voice_id))
    ), timeout=240, retries=2)
    if "UPLOAD_OK" in out:
        say("голос загружен на ПК")
        return True, "ok"
    return False, "upload failed"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
class Wc:
    """Namespace facade over this module for callers that expect `wc.Wc.*`.

    `voice_tab.py` / `train_manager.py` normally do `import colab_runtime as wc`
    and call module functions directly (wc.bringup, wc.vm_health, ...), which
    keeps working; Wc simply exposes the same functions as attributes for any
    code path that expects an object.
    """

    # module-level constants
    SESSION = SESSION
    CLOUD_PORT = CLOUD_PORT
    RUNTIME_PORT = RUNTIME_PORT
    HTTP_PORT = HTTP_PORT
    UPLOAD_PORT = UPLOAD_PORT

    # lifecycle / accounts
    account_dir = staticmethod(account_dir)
    account_env = staticmethod(account_env)
    find_colab = staticmethod(find_colab)
    find_ssh = staticmethod(find_ssh)
    run_colab = staticmethod(run_colab)
    list_accounts = staticmethod(list_accounts)
    account_numbers = staticmethod(account_numbers)
    active_account = staticmethod(active_account)
    set_active = staticmethod(set_active)
    mark_failed = staticmethod(mark_failed)
    clear_failed = staticmethod(clear_failed)
    account_order = staticmethod(account_order)
    email_for = staticmethod(email_for)
    session_status = staticmethod(session_status)
    stop_session = staticmethod(stop_session)
    ensure_t4 = staticmethod(ensure_t4)
    ensure_ssh_key = staticmethod(ensure_ssh_key)

    # tunnel
    tunnel_listening = staticmethod(tunnel_listening)
    tunnel_owner = staticmethod(tunnel_owner)
    ensure_tunnel = staticmethod(ensure_tunnel)
    kill_tunnel = staticmethod(kill_tunnel)

    # runtime transport
    is_transient = staticmethod(is_transient)
    vm_exec = staticmethod(vm_exec)
    vm_health = staticmethod(vm_health)
    push_file = staticmethod(push_file)
    pull_from_pc = staticmethod(pull_from_pc)
    remote_matches = staticmethod(remote_matches)
    vm_file_size = staticmethod(vm_file_size)
    fetch_file = staticmethod(fetch_file)
    ensure_file_servers = staticmethod(ensure_file_servers)
    ensure_fs_bundle = staticmethod(ensure_fs_bundle)
    wait_cloud_health = staticmethod(wait_cloud_health)

    # bring-up / voices
    bringup = staticmethod(bringup)
    switch_voice = staticmethod(switch_voice)
    boot_voice = staticmethod(boot_voice)
    ensure_voice_ready = staticmethod(ensure_voice_ready)
    vox_models_ready = staticmethod(vox_models_ready)

    # training transport
    train_setup = staticmethod(train_setup)
    train_start = staticmethod(train_start)
    train_status = staticmethod(train_status)
    train_cancel = staticmethod(train_cancel)
    train_upload = staticmethod(train_upload)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="VirtualLive Colab helpers (windows/macos/linux)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("which")
    sub.add_parser("check", help="diagnose accounts/colab/ssh/models/voice (no network)")
    sub.add_parser("tunnel")
    sub.add_parser("down")
    p = sub.add_parser("exec")
    p.add_argument("account", type=int)
    p.add_argument("script", nargs="?")
    p.add_argument("timeout", type=float, default=90)
    p = sub.add_parser("up")
    p.add_argument("--account", type=int, default=0)
    p.add_argument("--voice", default="")
    a = ap.parse_args()

    if a.cmd == "which":
        print(json.dumps(list_accounts(), ensure_ascii=False, indent=2))
        print("active:", active_account(), "order:", account_order(0))
    elif a.cmd == "check":
        ok_models, missing = vox_models_ready()
        print(json.dumps({
            "accounts_dir": ACCOUNTS,
            "accounts": list_accounts(),
            "active_account": active_account(),
            "colab": find_colab(),
            "colab_cmd": colab_command(),
            "ssh": find_ssh(),
            "ssh_key": os.path.isfile(SSH_KEY),
            "voices_dir": VOICES_DIR,
            "boot_voice": boot_voice(),
            "voices": sorted(
                n for n in (os.listdir(VOICES_DIR) if os.path.isdir(VOICES_DIR) else [])
                if os.path.isfile(os.path.join(VOICES_DIR, n, "voice.onnx"))
            ),
            "models_dir": MODELS_DIR,
            "models_ready": ok_models,
            "models_missing": missing,
        }, ensure_ascii=False, indent=2))
    elif a.cmd == "tunnel":
        n = active_account() or (account_order(0) or [0])[0]
        print("tunnel:", ensure_tunnel(n, CLOUD_PORT, SESSION, log=print))
    elif a.cmd == "down":
        kill_tunnel(CLOUD_PORT)
        for n in account_order(0):
            stop_session(n, SESSION)
        print("stopped")
    elif a.cmd == "exec":
        code = open(a.script, encoding="utf-8").read() if a.script else sys.stdin.read()
        print(vm_exec(a.account, code, timeout=a.timeout))
    elif a.cmd == "up":
        import io
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        res = bringup(a.account, a.voice, log=lambda m: print("[up]", m, flush=True))
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res.get("ok") else 1)
