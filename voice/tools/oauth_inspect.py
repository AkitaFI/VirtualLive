# -*- coding: utf-8 -*-
"""Inspect granted Google OAuth scopes in Colab account profiles.

Reads the plaintext token that ``colab-cli`` stores inside every isolated
account profile (``voice/accounts/accountN``):

* ``keyring_pass.cfg`` (written by ``keyrings.alt.file.PlaintextKeyring``);
* legacy ``.config/colab-cli/token.json``.

No keyring library, no Tk and no network are used: the file is a plain INI
with base64-encoded JSON, so reading it directly is deterministic and works
for all accounts in one process (keyring's platform root is cached at import).

Also knows about the "reconnect pending" marker written by
``login_helper.py --revoke-old`` when the old grant was revoked and the new
background verification of the account's Google permissions.

Used by the Install tab (scope list / warning / reconnect) and by the smoke
test in ``voice/tools/smoke_oauth_scopes.py``.
"""
from __future__ import annotations

import base64
import configparser
import glob
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
VOICE_DIR = os.path.dirname(HERE)
ROOT = os.path.dirname(VOICE_DIR)
LOGIN_HELPER = os.path.join(HERE, "login_helper.py")

PENDING_MARKER = ".oauth_reconnect_pending.json"
_KEYRING_SECTION = "google_2Dcolab_2Dcli"
_KEYRING_KEY = "oauth_5ftoken"


# --------------------------------------------------------------------------- #
# account directories
# --------------------------------------------------------------------------- #
def _voice_runtime():
    """Lazily import ``voice/colab_runtime.py`` (needs voice/ on sys.path)."""
    if VOICE_DIR not in sys.path:
        sys.path.insert(0, VOICE_DIR)
    import colab_runtime  # noqa: PLC0415

    return colab_runtime


def account_roots() -> list[str]:
    """Directories that can contain ``accountN`` profiles (new + legacy)."""
    roots: list[str] = []
    try:
        wc = _voice_runtime()
        for r in (wc.ACCOUNTS, getattr(wc, "LEGACY_ACCOUNTS", "")):
            if r and os.path.isdir(r) and os.path.abspath(r) not in {os.path.abspath(x) for x in roots}:
                roots.append(r)
    except Exception:  # noqa: BLE001
        env = (os.environ.get("VL_ACCOUNTS_DIR") or os.environ.get("RVC_ACCOUNTS_DIR") or "").strip()
        if env:
            r = os.path.abspath(os.path.expanduser(env))
            if os.path.isdir(r):
                roots.append(r)
        default = os.path.join(VOICE_DIR, "accounts")
        if not roots and os.path.isdir(default):
            roots.append(default)
    return roots


def account_dirs(n: int, roots: list[str] | None = None) -> list[str]:
    """All existing directories for account *n* (new root first, then legacy)."""
    out: list[str] = []
    for root in (roots if roots is not None else account_roots()):
        d = os.path.join(root, "account%d" % int(n))
        if os.path.isdir(d):
            out.append(d)
    return out


# --------------------------------------------------------------------------- #
# reconnect-pending marker
# --------------------------------------------------------------------------- #
def pending_marker_path(account_dir: str) -> str:
    return os.path.join(account_dir, PENDING_MARKER)


def write_pending_marker(account_dir: str, email: str = "", n: int = 0) -> None:
    """Remember that the old grant was revoked and sign-in has not finished."""
    try:
        os.makedirs(account_dir, exist_ok=True)
        with open(pending_marker_path(account_dir), "w", encoding="utf-8") as f:
            json.dump({"account": int(n), "email": email, "ts": time.time(),
                       "reason": "colab_only_reconnect"}, f)
    except Exception:  # noqa: BLE001
        pass


def read_pending_marker(account_dir: str) -> dict | None:
    try:
        with open(pending_marker_path(account_dir), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return None


def clear_pending_marker(account_dir: str) -> None:
    try:
        os.remove(pending_marker_path(account_dir))
    except OSError:
        pass


def _pending_accounts(roots: list[str] | None = None) -> list[dict]:
    out: list[dict] = []
    for root in (roots if roots is not None else account_roots()):
        for d in sorted(glob.glob(os.path.join(root, "account*"))):
            if not os.path.isdir(d):
                continue
            name = os.path.basename(d)
            try:
                n = int(name[len("account"):])
            except ValueError:
                continue
            marker = read_pending_marker(d)
            if marker is None:
                continue
            out.append({"n": n, "dir": d, "email": str(marker.get("email") or ""),
                        "ts": marker.get("ts") or 0.0})
    return out


# --------------------------------------------------------------------------- #
# token files
# --------------------------------------------------------------------------- #
def _decode_token_value(value: str):
    """Decode a keyring_pass.cfg token value (base64 JSON) or plain JSON."""
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    # Plain JSON (some custom/legacy token files).
    if raw.startswith("{"):
        try:
            return json.loads(raw)
        except Exception:  # noqa: BLE001
            return None
    compact = "".join(raw.split())
    try:
        data = base64.b64decode(compact)
    except Exception:  # noqa: BLE001
        return None
    try:
        return json.loads(data.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None


def _read_keyring_token(account_dir: str) -> tuple[dict | None, str]:
    """Find and parse ``keyring_pass.cfg`` under *account_dir*."""
    try:
        for root, _dirs, files in os.walk(account_dir):
            if "keyring_pass.cfg" not in files:
                continue
            path = os.path.join(root, "keyring_pass.cfg")
            cp = configparser.RawConfigParser()
            try:
                # RawConfigParser.read() does not accept ``errors=`` on all
                # Python versions (3.11 raises TypeError); open explicitly so
                # the file is never decoded strictly.
                with open(path, encoding="utf-8", errors="replace") as f:
                    cp.read_file(f)
            except Exception:  # noqa: BLE001
                continue
            candidates: list[str] = []
            if cp.has_section(_KEYRING_SECTION) and cp.has_option(_KEYRING_SECTION, _KEYRING_KEY):
                candidates.append(cp.get(_KEYRING_SECTION, _KEYRING_KEY))
            else:
                for sec in cp.sections():
                    if "google" not in sec.lower() or "colab" not in sec.lower():
                        continue
                    for key, val in cp.items(sec):
                        if "oauth" in key.lower() or "token" in key.lower():
                            candidates.append(val)
                if not candidates:
                    for sec in cp.sections():
                        for key, val in cp.items(sec):
                            if "oauth" in key.lower() and "token" in key.lower():
                                candidates.append(val)
            for val in candidates:
                tok = _decode_token_value(val)
                if isinstance(tok, dict) and (tok.get("refresh_token") or tok.get("token")):
                    return tok, path
    except Exception:  # noqa: BLE001
        pass
    return None, ""


def _read_legacy_token(account_dir: str) -> tuple[dict | None, str]:
    path = os.path.join(account_dir, ".config", "colab-cli", "token.json")
    try:
        if os.path.isfile(path) and os.path.getsize(path) > 2:
            with open(path, encoding="utf-8", errors="replace") as f:
                tok = json.load(f)
            if isinstance(tok, dict):
                return tok, path
    except Exception:  # noqa: BLE001
        pass
    return None, ""


def read_token_info(account_dir: str) -> dict | None:
    """Read the stored token JSON for an account profile.

    Returns ``{"token": dict, "source": path}`` or ``None``.  The keyring file
    wins over the legacy ``token.json`` (colab-cli deletes the legacy file once
    the keyring is written).
    """
    tok, src = _read_keyring_token(account_dir)
    if tok is None:
        tok, src = _read_legacy_token(account_dir)
    if tok is None:
        return None
    return {"token": tok, "source": src}


def read_email(account_dir: str) -> str:
    try:
        with open(os.path.join(account_dir, "email.txt"), encoding="utf-8") as f:
            return f.read().strip().splitlines()[0].strip()
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------- #
# scope report
# --------------------------------------------------------------------------- #
def _policy():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import oauth_scopes  # noqa: PLC0415

    return oauth_scopes


def inspect_account(n: int, email: str = "", account_dir: str | None = None,
                    roots: list[str] | None = None) -> dict:
    """Scope/permission report for one account (no network)."""
    pol = _policy()
    dirs = [account_dir] if account_dir else account_dirs(n, roots=roots)
    info = None
    used_dir = dirs[0] if dirs else ""
    for d in dirs:
        info = read_token_info(d)
        if info is not None:
            used_dir = d
            break
    email = email or (read_email(used_dir) if used_dir else "")
    marker = None
    marker_dir = ""
    for d in dirs:
        marker = read_pending_marker(d)
        if marker is not None:
            marker_dir = d
            if not email:
                email = str(marker.get("email") or "")
            break
    tok = (info or {}).get("token") or {}
    raw_scopes = tok.get("scopes")
    if raw_scopes is None:
        raw_scopes = tok.get("scope")
    scopes = pol.normalize_scopes(raw_scopes)
    known = bool(scopes)
    has_token = bool(tok.get("refresh_token") or tok.get("token"))
    pending = bool(marker is not None and not has_token)
    drive = pol.has_drive_access(scopes)
    extra = pol.extra_scopes(scopes)
    missing = pol.missing_required(scopes)
    colab_only = pol.is_colab_only(scopes)
    needs = bool(pending or (has_token and (drive or bool(extra) or not known or bool(missing))))
    return {
        "n": int(n),
        "email": email,
        "has_token": has_token,
        "pending": pending,
        "known": known,
        "scopes": scopes,
        "tokens": pol.describe(scopes),
        "drive": drive,
        "extra": extra,
        "missing": missing,
        "colab_only": colab_only,
        "needs_reconnect": needs,
        "source": (info or {}).get("source") or marker_dir,
        "dir": used_dir or marker_dir,
    }


def inspect_accounts(items: list[dict] | None = None,
                     roots: list[str] | None = None) -> list[dict]:
    """Report for every known account (tokens + pending reconnect markers).

    ``items`` is the ``colab_runtime.list_accounts()`` output; when omitted it
    is fetched lazily.  Pending accounts (token revoked, sign-in unfinished)
    are included with ``pending=True`` so the UI can offer a retry.
    """
    if items is None:
        try:
            wc = _voice_runtime()
            items = wc.list_accounts()
        except Exception:  # noqa: BLE001
            items = []
    by_n: dict[int, dict] = {}
    for it in items or []:
        try:
            n = int(it.get("n") or 0)
        except Exception:  # noqa: BLE001
            continue
        if n > 0:
            by_n[n] = {"n": n, "email": it.get("email") or ""}
    for p in _pending_accounts(roots=roots):
        if p["n"] not in by_n:
            by_n[p["n"]] = {"n": p["n"], "email": p.get("email") or ""}
    return [inspect_account(n, email=rec.get("email") or "", roots=roots)
            for n, rec in sorted(by_n.items())]


def needs_reconnect(accounts: list[dict] | None = None,
                    roots: list[str] | None = None) -> list[dict]:
    """Accounts whose stored token still has extra/Drive permissions or is
    pending reconnection."""
    accs = accounts if accounts is not None else inspect_accounts(roots=roots)
    return [a for a in accs if a.get("needs_reconnect")]


# --------------------------------------------------------------------------- #
# login helper process helpers (used by the Install tab)
# --------------------------------------------------------------------------- #
def _hidden_kwargs() -> dict:
    if os.name != "nt":
        return {}
    kw: dict = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0x08000000}
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kw["startupinfo"] = si
    except Exception:  # noqa: BLE001
        pass
    return kw


def _can_login(py: str) -> bool:
    if not py or not os.path.isfile(py):
        return False
    try:
        p = subprocess.run(
            [py, "-c", "import colab_cli, keyring, google_auth_oauthlib"],
            capture_output=True, timeout=25, stdin=subprocess.DEVNULL,
            **_hidden_kwargs(),
        )
        return p.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def login_python() -> str:
    """Interpreter that can run ``login_helper.py`` (colab_cli + google-auth).

    Same resolution as the Voice tab: bundled runtime python first, then
    legacy ``voice/pycolab``, then the current interpreter.
    """
    cands: list[str] = []
    try:
        wc = _voice_runtime()
        cands.append(wc.python_for_colab())
    except Exception:  # noqa: BLE001
        pass
    if os.name == "nt":
        cands += [os.path.join(ROOT, "runtime", "python", "python.exe"),
                  os.path.join(ROOT, "runtime", "python", "Scripts", "python.exe")]
    else:
        cands += [os.path.join(ROOT, "runtime", "python", "bin", "python3"),
                  os.path.join(ROOT, "runtime", "python", "bin", "python")]
    cands.append(sys.executable)
    seen: set[str] = set()
    for py in cands:
        if not py or py in seen:
            continue
        seen.add(py)
        if _can_login(py):
            return py
    try:
        wc = _voice_runtime()
        return wc.python_for_colab() or sys.executable
    except Exception:  # noqa: BLE001
        return sys.executable


def login_command(python: str, account: int, port: int, *,
                  revoke_old: bool = True, wait: int = 600,
                  helper: str | None = None) -> list[str]:
    """argv for ``login_helper.py`` (reconnect = revoke old grant first)."""
    cmd = [python, "-u", helper or LOGIN_HELPER, "--account", str(int(account)),
           "--port", str(int(port)), "--wait", str(int(wait))]
    if revoke_old:
        cmd.append("--revoke-old")
    return cmd


__all__ = [
    "HERE", "VOICE_DIR", "ROOT", "LOGIN_HELPER", "PENDING_MARKER",
    "account_roots", "account_dirs", "pending_marker_path", "write_pending_marker",
    "read_pending_marker", "clear_pending_marker", "read_token_info", "read_email",
    "inspect_account", "inspect_accounts", "needs_reconnect", "login_python",
    "login_command",
]
