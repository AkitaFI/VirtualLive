# -*- coding: utf-8 -*-
"""Native Windows Colab CLI account wrapper (no WSL).

Every Google account lives in its own directory under rvc-cloud/winaccounts/accountN
with its OWN USERPROFILE/HOME/APPDATA/LOCALAPPDATA so colab-cli keeps its OAuth
token (plaintext keyring) and session state isolated per account.

Usage as a small CLI for debugging:
    python wincolab.py which            -> account dirs with tokens + emails
    python wincolab.py exec <N> <script.py> [timeout]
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

HERE = os.path.dirname(os.path.abspath(__file__))
WS = os.path.dirname(HERE)
ACCOUNTS = os.path.join(HERE, "winaccounts")
PYCOLAB = os.path.join(HERE, "pycolab")
COLAB = os.path.join(PYCOLAB, "Scripts", "colab.exe")
COLAB_PY = os.path.join(PYCOLAB, "Scripts", "python.exe")
SSH = r"C:\Windows\System32\OpenSSH\ssh.exe"
SSH_KEY = os.path.join(os.path.expanduser("~"), ".ssh", "id_ed25519")
LOGS = os.path.join(HERE, "logs")
SESSION = os.environ.get("RVC_COLAB_SESSION", "rvc")
CLOUD_PORT = 8788
RUNTIME_PORT = 8765
HTTP_PORT = 19000
UPLOAD_PORT = 19002

# --- hidden console windows ------------------------------------------------- #
# The launcher runs under pythonw with no console; every child console process
# (colab.exe, taskkill, ssh, http server) would otherwise flash a black window
# on the user's desktop.  Applied to every subprocess.run/Popen in this module.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0x08000000


def _hidden_si():
    """STARTUPINFO that asks Windows to show the child window minimized/hidden."""
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        return si
    except Exception:  # noqa: BLE001
        return None


def _hidden_kwargs() -> dict:
    """Keyword args hiding the console window for subprocess.run/Popen."""
    kw = {"creationflags": CREATE_NO_WINDOW}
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
    """Env that isolates colab-cli state for account n."""
    a = account_dir(n)
    env = dict(os.environ)
    env["USERPROFILE"] = a
    env["HOME"] = a
    env["APPDATA"] = os.path.join(a, "AppData", "Roaming")
    env["LOCALAPPDATA"] = os.path.join(a, "AppData", "Local")
    env["PYTHON_KEYRING_BACKEND"] = "keyrings.alt.file.PlaintextKeyring"
    env["PYTHONIOENCODING"] = "utf-8"
    for k in ("XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        env.pop(k, None)
    return env


def find_colab() -> str:
    """Prefer the bundled colab-cli; fall back to `colab` on PATH."""
    if os.path.isfile(COLAB):
        return COLAB
    w = shutil.which("colab")
    return w or COLAB


def run_colab(n: int, args: list[str], timeout: float = 120.0, stdin_text: str | None = None,
              extra_env: dict | None = None) -> tuple[int, str]:
    env = account_env(n)
    if extra_env:
        env.update(extra_env)
    try:
        p = _run_hidden([find_colab()] + list(args), env=env,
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


def _has_token(n: int) -> bool:
    """Check the account's plaintext keyring for an oauth token (fast, no network)."""
    kp = os.path.join(account_dir(n), "AppData", "Local", "Python Keyring", "keyring_pass.cfg")
    try:
        with open(kp, encoding="utf-8", errors="replace") as f:
            txt = f.read()
        return "oauth_5ftoken" in txt or "oauth_token" in txt
    except Exception:
        return False


def account_numbers() -> list[int]:
    out = []
    if os.path.isdir(ACCOUNTS):
        for name in os.listdir(ACCOUNTS):
            if name.startswith("account"):
                try:
                    n = int(name[len("account"):])
                except ValueError:
                    continue
                if os.path.isdir(os.path.join(ACCOUNTS, name)):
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
    for sub in (os.path.join(a, "AppData", "Local", "Python Keyring"),
                os.path.join(a, "AppData", "Roaming"),
                os.path.join(a, ".config", "colab-cli")):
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


def _win_ssh_config(session: str) -> str:
    """Write an ssh config that routes colab-runtime through colab-cli proxy."""
    os.makedirs(LOGS, exist_ok=True)
    cfg = os.path.join(LOGS, "win_ssh_config")
    colab = find_colab()
    text = (
        "Host colab-runtime\n"
        "  HostName colab-runtime\n"
        "  User root\n"
        "  StrictHostKeyChecking no\n"
        "  UserKnownHostsFile NUL\n"
        "  LogLevel ERROR\n"
        "  ExitOnForwardFailure yes\n"
        "  ServerAliveInterval 20\n"
        "  ServerAliveCountMax 3\n"
        '  ProxyCommand "%s" ssh --proxy-mode -s %s --identity "%s"\n'
        % (colab, session, SSH_KEY)
    )
    with open(cfg, "w", encoding="ascii") as f:
        f.write(text)
    return cfg


def kill_tunnel(port: int = CLOUD_PORT) -> None:
    pidfile = os.path.join(LOGS, "win_ssh_tunnel_%d.pid" % port)
    try:
        with open(pidfile, encoding="utf-8") as f:
            pid = int(f.read().strip())
        _run_hidden(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=20)
    except Exception:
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
    """Open the Windows-native SSH tunnel: local 8788->8765, reverse 19000/19002."""
    def say(m):
        if log:
            log(m)

    if tunnel_listening(port) and tunnel_owner(port) == n:
        say("туннель уже поднят на 127.0.0.1:%d" % port)
        return True
    if tunnel_listening(port):
        kill_tunnel(port)
        time.sleep(1.0)
    cfg = _win_ssh_config(session)
    env = account_env(n)
    args = [SSH, "-i", SSH_KEY, "-F", cfg, "-N",
            "-L", "127.0.0.1:%d:127.0.0.1:%d" % (port, RUNTIME_PORT),
            "-R", "127.0.0.1:%d:127.0.0.1:%d" % (HTTP_PORT, HTTP_PORT),
            "-R", "127.0.0.1:%d:127.0.0.1:%d" % (UPLOAD_PORT, UPLOAD_PORT),
            "colab-runtime"]
    out_path = os.path.join(LOGS, "win_ssh_tunnel_%d.out" % port)
    err_path = os.path.join(LOGS, "win_ssh_tunnel_%d.err" % port)
    for attempt in (1, 2):
        fout = open(out_path, "w", encoding="utf-8", errors="replace")
        ferr = open(err_path, "w", encoding="utf-8", errors="replace")
        p = _popen_hidden(args, env=env, stdout=fout, stderr=ferr)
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
    # server root is the workspace, so the URL path is the file's path relative
    # to WS (works for rvc-cloud/*.py and for anything under the workspace).
    rel = None
    try:
        rp_rel = os.path.relpath(os.path.abspath(local_path), os.path.abspath(WS))
        if not rp_rel.startswith(".."):
            rel = rp_rel.replace(os.sep, "/")
    except Exception:  # noqa: BLE001
        rel = None
    if not rel:
        rel = "rvc-cloud/" + name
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
PACK_ZIP = os.path.join(WS, "RVC-Voice-Cloud-Pack.zip")
PACK_SIZE = 389772205

# Shared-T4 runtime: the face-swap service runs next to the RVC server in the
# SAME runtime/tunnel (auto-detected by server_streaming.py on 127.0.0.1:8766).
FS_RUNTIME_ITEMS = [
    (FS_BOOT_PY, "rvc-cloud/fs_bootstrap.py", "/content/fs_bootstrap.py"),
    (FS_SERVICE_PY, "faceswap/fs_service.py", "/content/faceswap/fs_service.py"),
    (FS_LOOK_PY, "faceswap/dlc_look.py", "/content/faceswap/dlc_look.py"),
    (FS_BLEND_PY, "faceswap/blending.py", "/content/faceswap/blending.py"),
]


def _fs_items() -> list[tuple[str, str, str]]:
    """Runtime items for the shared face-swap service that exist locally."""
    return [(l, r, d) for l, r, d in FS_RUNTIME_ITEMS if os.path.isfile(l)]


def runtime_items() -> list[tuple[str, str, str]]:
    """All files pushed to a shared runtime (RVC server + face-swap service)."""
    return [
        (BOOTSTRAP_PY, "rvc-cloud/colab_bootstrap.py", "/content/colab_bootstrap.py"),
        (SERVER_PY, "rvc-cloud/server_streaming.py", "/content/rvc-cloud/server_streaming.py"),
        (ONNX_PY, "rvc-cloud/rvc_onnx.py", "/content/rvc-cloud/rvc_onnx.py"),
    ] + _fs_items()


def ensure_file_servers(log=None) -> bool:
    """Start native Windows static (19000) and upload (19002) servers if down."""
    def say(m):
        if log:
            log(m)

    ok = True
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/rvc-cloud/voices/voices.json" % HTTP_PORT, timeout=3) as r:
            r.read(16)
    except Exception:
        say("запускаю файловый сервер 19000…")
        py = sys.executable
        os.makedirs(LOGS, exist_ok=True)
        fout = open(os.path.join(LOGS, "win_http19000.log"), "a", encoding="utf-8")
        ferr = open(os.path.join(LOGS, "win_http19000.err"), "a", encoding="utf-8")
        _popen_hidden([py, "-m", "http.server", str(HTTP_PORT), "--bind", "127.0.0.1", "--directory", WS],
                      stdout=fout, stderr=ferr)
        time.sleep(2)
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/health" % UPLOAD_PORT, timeout=3) as r:
            r.read(16)
    except Exception:
        say("запускаю приёмник загрузок 19002…")
        py = sys.executable
        os.makedirs(LOGS, exist_ok=True)
        fout = open(os.path.join(LOGS, "win_upload19002.log"), "a", encoding="utf-8")
        ferr = open(os.path.join(LOGS, "win_upload19002.err"), "a", encoding="utf-8")
        _popen_hidden([py, os.path.join(HERE, "rvc_upload_server.py"), "--port", str(UPLOAD_PORT),
                       "--dir", os.path.join(HERE, "voices_incoming")],
                      stdout=fout, stderr=ferr)
        time.sleep(1.5)
    return ok


def vm_has_pack(n: int) -> bool:
    return vm_file_size(n, "/content/cloud-pack/voice/voice.onnx") > 10_000_000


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
        if h.get("fs_attached"):
            say("сервис замены лиц уже подключён к общему T4")
            return True
        say("подключаю сервис замены лиц к общему T4 (тот же сервер, без второй T4)…")
        out = vm_exec(n, (
            "import subprocess, sys\n"
            "p='/content/fs_bootstrap.py'\n"
            "r=subprocess.run([sys.executable,'-u',p], capture_output=True, text=True, timeout=120)\n"
            "print((r.stdout or '')[-800:])\n"
            "print('FSB_RC', r.returncode)\n"
        ), timeout=150, retries=2)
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
        want = {dst: os.path.getsize(local) for local, _rel, dst in runtime_items()}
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

    def missing() -> tuple[list[tuple[str, str, str]], bool]:
        """(missing items, confirmed).  confirmed=False means the runtime did
        not give a usable answer (lost/empty reply) — never treat that as
        'scripts are present'."""
        want = {dst: os.path.getsize(local) for local, _rel, dst in items}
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
            return [(local, rel, dst) for local, rel, dst in items if dst in out], True
        # unknown/empty answer: re-check once (never assume success on silence)
        out = vm_exec(n, script, timeout=45, retries=4)
        if "SCRIPTS_OK" in out:
            return [], True
        if "SCRIPTS_MISSING" in out:
            return [(local, rel, dst) for local, rel, dst in items if dst in out], True
        # cannot confirm: report everything as needing a push
        return list(items), False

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

    # pull the voice pack (389 MB) from this PC over the reverse tunnel if absent
    if vm_has_pack(n):
        say("пакет голосов уже распакован на рантайме")
        return True
    sz = vm_file_size(n, "/content/RVC-Voice-Cloud-Pack.zip")
    if sz == PACK_SIZE:
        say("пакет уже скачан на рантайм")
        return True
    say("рантайм скачивает пакет голосов с ПК через туннель (~30–90 с)…")
    vm_exec(n, (
        "import subprocess, os\n"
        "subprocess.Popen(['bash','-lc','rm -f /content/RVC-Voice-Cloud-Pack.zip /content/.pack_dl.log; "
        "nohup curl -sS -f -m 900 -o /content/RVC-Voice-Cloud-Pack.zip "
        "http://127.0.0.1:%d/RVC-Voice-Cloud-Pack.zip > /content/.pack_dl.log 2>&1 &'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print('DL_STARTED')\n" % HTTP_PORT
    ), timeout=60, retries=2)
    t0 = time.time()
    while time.time() - t0 < 420:
        time.sleep(6)
        sz = vm_file_size(n, "/content/RVC-Voice-Cloud-Pack.zip")
        if sz == PACK_SIZE:
            say("пакет скачан (%d байт)" % sz)
            return True
    say("пакет не скачался за 7 мин (получено %d из %d)" % (sz, PACK_SIZE))
    return False


def _bootstrap(n: int, voice_id: str, log=None) -> bool:
    """Run colab_bootstrap.py on the runtime; tolerate lost exec replies."""
    def say(m):
        if log:
            log(m)

    say("бутстрап: распаковка пакета, зависимости, запуск сервера…")
    code = (
        "import os, runpy\n"
        "os.environ['RVC_BOOT_VOICE'] = %s\n"
        "runpy.run_path('/content/colab_bootstrap.py', run_name='__main__')\n" % json.dumps(voice_id or "rvc_voice")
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
        if "NO GPU" in last or "server not ready" in last or "zip size mismatch" in last:
            break  # deterministic failure, retrying the same thing will not help
        say("бутстрап: пустой/сетевой ответ (попытка %d/3), повтор" % attempt)
        time.sleep(4)
    say("бутстрап не завершился: %s" % (last.strip()[-300:] or "пустой ответ"))
    return False


def switch_voice(n: int, voice_id: str, log=None) -> bool:
    """Pull voices/<id>/ files from PC (19000) into /content/voices/<id>/ and POST /voice."""
    def say(m):
        if log:
            log(m)

    if not voice_id:
        return False
    say("синхронизирую голос '%s' на Colab…" % voice_id)
    # sizes of local files (only those that exist)
    files = {}
    vdir = os.path.join(HERE, "voices", voice_id)
    for fn in ("voice.onnx", "index.npy", "rvc.json", "meta.json", "reference.wav"):
        p = os.path.join(vdir, fn)
        if os.path.isfile(p):
            files[fn] = os.path.getsize(p)
    if "voice.onnx" not in files:
        say("локально нет голоса '%s'" % voice_id)
        return False
    script = (
        "import json, os, urllib.request\n"
        "vid = %s\n"
        "files = %s\n"
        "d = '/content/voices/' + vid\n"
        "os.makedirs(d, exist_ok=True)\n"
        "base = 'http://127.0.0.1:%d/rvc-cloud/voices/' + vid + '/'\n"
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
    out = vm_exec(n, script, timeout=300, retries=2)
    if "SYNCED" not in out:
        say("синхронизация не удалась: %s" % out.strip()[-200:])
        return False
    import urllib.parse
    url = "http://127.0.0.1:%d/voice?id=%s" % (CLOUD_PORT, urllib.parse.quote(voice_id))
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(url, method="POST", data=b"")
            with urllib.request.urlopen(req, timeout=180) as r:
                resp = json.loads(r.read().decode("utf-8", "replace"))
            say("сервер переключён на '%s'" % voice_id)
            return True
        except Exception as e:  # noqa: BLE001
            if attempt == 3:
                say("POST /voice не удался: %r" % (e,))
                return False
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
        ("rvc-cloud/train/train_common.py", "/content/train/train_common.py"),
        ("rvc-cloud/train/train_runner.py", "/content/train/train_runner.py"),
    ]
    if with_setup:
        items.append(("rvc-cloud/train/train_setup.py", "/content/train/train_setup.py"))
        for fn in ("mimicore_train.py", "onnx_export.py", "applio_patches.py"):
            items.append(("rvc-cloud/train/" + fn, "/content/train/tools/" + fn))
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
        "manifest": "http://127.0.0.1:%d/rvc-cloud/train_jobs/%s/dataset_manifest.json" % (HTTP_PORT, job_id),
        "data": "http://127.0.0.1:%d/rvc-cloud/train_jobs/%s/dataset" % (HTTP_PORT, job_id),
        "upload": "http://127.0.0.1:%d/upload" % UPLOAD_PORT,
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
        "    if 'mimicore_train.py' in cl and rname and ('\\x00' + rname + '\\x00') in cl: pids.add(int(ent))\n"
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

    `RVC_Launcher.py` / `train_manager.py` normally do `import wincolab as wc`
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
    wait_cloud_health = staticmethod(wait_cloud_health)

    # bring-up / voices
    bringup = staticmethod(bringup)
    switch_voice = staticmethod(switch_voice)

    # training transport
    train_setup = staticmethod(train_setup)
    train_start = staticmethod(train_start)
    train_status = staticmethod(train_status)
    train_cancel = staticmethod(train_cancel)
    train_upload = staticmethod(train_upload)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Native Windows Colab helpers")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("which")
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
