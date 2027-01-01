# -*- coding: utf-8 -*-
"""Account administration for the Install tab: revoke Google access / remove account.

VirtualLive stores one Google account per profile under
``voice/accounts/accountN`` (a plaintext keyring with the OAuth token, an
``email.txt`` and colab-cli state).  Earlier versions only offered "add" and
"reconnect"; this module adds the two missing actions the UI exposes in the
Install tab → Manage Google account card:

* :func:`revoke_access` — revoke the account's Google grant at
  ``https://oauth2.googleapis.com/revoke`` and clear the local token.  The
  profile folder stays; the account then shows as "awaiting sign-in".
* :func:`remove_account` — best-effort revoke, then delete the local profile
  ``voice/accounts/accountN`` and move the active account to the next
  remaining one.  Voices, models and settings are never touched.
* :func:`account_summary` — read-only snapshot for the UI (summarises the
  token/scopes via ``oauth_inspect``, the local session state via
  ``colab_runtime``).

The UI (``vl/install_tab.py``) calls these in a worker thread.  None of the
public functions raise to the caller: they return dicts with ``ok``/``error``.

CLI (headless use / tests)::

    python voice/tools/account_admin.py list
    python voice/tools/account_admin.py revoke <n> [--no-clear]
    python voice/tools/account_admin.py remove <n> [--keep-token]

``VL_ACCOUNTS_DIR`` (honoured by ``colab_runtime``) redirects the accounts root
so tests never touch real profiles.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
VOICE_DIR = os.path.dirname(HERE)
if VOICE_DIR not in sys.path:
    sys.path.insert(0, VOICE_DIR)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

REVOKE_URL = (os.environ.get("VL_OAUTH_REVOKE_URL") or "").strip() \
    or "https://oauth2.googleapis.com/revoke"


def _imports():
    """Lazy imports so the module also works in a bare interpreter."""
    import colab_runtime as wc  # noqa: PLC0415
    import oauth_inspect  # noqa: PLC0415
    import oauth_scopes  # noqa: PLC0415
    return wc, oauth_inspect, oauth_scopes


# --------------------------------------------------------------------------- #
# path safety
# --------------------------------------------------------------------------- #
def _valid_n(n) -> int:
    """Strict account number: positive int (or digit string) in 1..9999.

    Rejects floats/bools/traversal strings so a caller can only ever name
    ``accountN`` directly under the accounts root.
    """
    if isinstance(n, bool):
        raise ValueError("invalid account number: %r" % (n,))
    if isinstance(n, int):
        v = n
    elif isinstance(n, str) and n.strip().isdigit():
        v = int(n.strip())
    else:
        raise ValueError("invalid account number: %r" % (n,))
    if v < 1 or v > 9999:
        raise ValueError("invalid account number: %r" % (n,))
    return v


def _profile_dir(wc, n: int, accounts_root: str | None = None) -> str:
    """Absolute path of ``accountN``; never escapes the accounts root.

    Rejects non-integer/out-of-range numbers (so ``../x`` can never be
    expressed), and validates the *resolved* path: the account directory must
    resolve to a direct child named ``accountN`` of the resolved root (no
    symlink/junction escaping the accounts root).
    """
    n = _valid_n(n)
    root = os.path.abspath(accounts_root) if accounts_root else os.path.abspath(wc.ACCOUNTS)
    name = "account%d" % n
    path = os.path.abspath(os.path.join(root, name))
    real_root = os.path.normcase(os.path.realpath(root))
    real_path = os.path.realpath(path)
    if (os.path.normcase(os.path.dirname(real_path)) != real_root
            or os.path.basename(real_path) != name):
        raise ValueError("account path escapes the accounts root: %s" % path)
    return path


# --------------------------------------------------------------------------- #
# token helpers (plaintext keyring / legacy token.json)
# --------------------------------------------------------------------------- #
def _read_token(account_dir: str) -> tuple[dict | None, str]:
    """(token dict, source) for an account profile (no network, no keyring lib)."""
    _wc, oauth_inspect, _scopes = _imports()
    info = oauth_inspect.read_token_info(account_dir)
    if not info:
        return None, ""
    return info.get("token") or {}, info.get("source") or ""


def _token_secret(tok: dict | None) -> str:
    if not isinstance(tok, dict):
        return ""
    return str(tok.get("refresh_token") or tok.get("token") or "").strip()


def _stored_token_unreadable(account_dir: str) -> bool:
    """True when a token-ish value/file exists but ``oauth_inspect`` cannot parse it.

    Distinguishes "never signed in" (safe: nothing to revoke) from "token is
    there but unreadable" (we must NOT claim nothing to revoke and must NOT
    discard the only copy of a possibly valid token).
    """
    import configparser  # noqa: PLC0415

    for root, _dirs, files in os.walk(account_dir):
        if "keyring_pass.cfg" not in files:
            continue
        path = os.path.join(root, "keyring_pass.cfg")
        try:
            cp = configparser.RawConfigParser()
            with open(path, encoding="utf-8", errors="replace") as f:
                cp.read_file(f)
            for sec in cp.sections():
                for key, val in cp.items(sec):
                    if ("oauth" in key.lower() or "token" in key.lower()) and (val or "").strip():
                        return True
        except Exception:  # noqa: BLE001
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    txt = f.read()
                if "oauth" in txt.lower() or "token" in txt.lower():
                    return True
            except OSError:
                pass
    legacy = os.path.join(account_dir, ".config", "colab-cli", "token.json")
    try:
        if os.path.isfile(legacy) and os.path.getsize(legacy) > 2:
            with open(legacy, encoding="utf-8", errors="replace") as f:
                return "token" in f.read().lower()
    except OSError:
        pass
    return False


def _session_state(account_dir: str) -> tuple[bool, int]:
    """(any_session_busy, session_count) from colab-cli's local sessions.json.

    Read-only and local (no network): ``running`` is the field colab-cli keeps
    while exec/run/automation is active on that session.
    """
    path = os.path.join(account_dir, ".config", "colab-cli", "sessions.json")
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except Exception:  # noqa: BLE001
        return False, 0
    if not isinstance(data, dict):
        return False, 0
    busy = any(isinstance(v, dict) and bool(v.get("running")) for v in data.values())
    return busy, len(data)


# --------------------------------------------------------------------------- #
# Google revoke
# --------------------------------------------------------------------------- #
def _post_revoke(token: str, *, url: str = REVOKE_URL, timeout: float = 20.0) -> tuple[bool, str]:
    """Revoke a token/grant at Google (RFC 7009).  Never raises.

    Returns ``(ok, detail)``.  ``invalid_token`` is treated as success: Google
    says the token is already invalid, so no grant is left to revoke.
    """
    if not token:
        return True, "no token to revoke"
    data = urllib.parse.urlencode({"token": token}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(4096)
        return True, "revoked (HTTP 200)"
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        low = body.lower()
        if "invalid_token" in low or "invalid token" in low:
            # Google says the token is already invalid/revoked: no grant is left.
            return True, "token already invalid (HTTP %s invalid_token)" % exc.code
        return False, "HTTP %s: %s" % (exc.code, (body or "")[:160].replace("\n", " "))
    except urllib.error.URLError as exc:
        return False, "network unavailable: %s" % (exc.reason,)
    except Exception as exc:  # noqa: BLE001
        return False, "%s: %s" % (type(exc).__name__, exc)


def _clear_local_token(wc, account_dir: str) -> None:
    """Remove the account's local token so the revoked grant is not reused.

    Clears both the plaintext keyring file entry and a legacy ``token.json``,
    and drops stale pending OAuth states.  Keeps the profile folder itself.
    """
    # 1) plaintext keyring: remove the oauth_token option (or the whole file if
    #    it only holds that entry).  keyring_pass.cfg is simple INI.
    import configparser  # noqa: PLC0415

    for root, _dirs, files in os.walk(account_dir):
        if "keyring_pass.cfg" not in files:
            continue
        path = os.path.join(root, "keyring_pass.cfg")
        try:
            cp = configparser.RawConfigParser()
            with open(path, encoding="utf-8", errors="replace") as f:
                cp.read_file(f)
            changed = False
            for sec in list(cp.sections()):
                for key in list(cp.options(sec)):
                    if "oauth" in key.lower() or "token" in key.lower():
                        cp.remove_option(sec, key)
                        changed = True
            if changed:
                secs_left = [s for s in cp.sections() if cp.options(s)]
                if secs_left:
                    with open(path, "w", encoding="utf-8") as f:
                        cp.write(f)
                else:
                    os.remove(path)
        except Exception:  # noqa: BLE001
            # unknown format: fall back to truncating the file (no token left)
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write("")
            except OSError:
                pass
    # 2) legacy token file
    for rel in (os.path.join(".config", "colab-cli", "token.json"),
                os.path.join("AppData", "Roaming", "colab-cli", "token.json")):
        p = os.path.join(account_dir, rel)
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass
    # 2b) colab-cli's own legacy migration path (also in AppData/Roaming on
    #     Windows when USERPROFILE differs from HOME); catch it wherever it is.
    for root, _dirs, files in os.walk(account_dir):
        if "token.json" in files and os.path.basename(root) == "colab-cli":
            try:
                os.remove(os.path.join(root, "token.json"))
            except OSError:
                pass
    # 3) stale pending OAuth states
    try:
        shutil.rmtree(os.path.join(account_dir, "pending_oauth"), ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass
    return None


def _write_marker(account_dir: str, email: str = "", n: int = 0) -> None:
    try:
        _wc, oauth_inspect, _scopes = _imports()
        oauth_inspect.write_pending_marker(account_dir, email=email, n=n)
    except Exception:  # noqa: BLE001
        pass


def _email_for(account_dir: str) -> str:
    """Best local email for the profile (email.txt, else existing marker)."""
    try:
        _wc, oi, _scopes = _imports()
        email = oi.read_email(account_dir) or ""
        if not email:
            marker = oi.read_pending_marker(account_dir) or {}
            email = str(marker.get("email") or "")
        return email
    except Exception:  # noqa: BLE001
        return ""


def _read_active(wc, root: str) -> int:
    """Active account number stored in *root* (0 when missing/corrupt)."""
    try:
        with open(os.path.join(root, "active"), encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except Exception:  # noqa: BLE001
        return 0


def _write_active(wc, root: str, n: int) -> None:
    """Point ``active`` in *root* at account *n*; 0 clears it.

    ``wc.set_active`` always writes to ``wc.ACCOUNTS``, so when a caller passes a
    different ``accounts_root`` (tests) the pointer is written next to the
    profiles instead — the real accounts root is never modified.
    """
    same = os.path.abspath(root) == os.path.abspath(getattr(wc, "ACCOUNTS", "") or "")
    wrote = False
    try:
        if same:
            wc.set_active(int(n))
            wrote = True
    except Exception:  # noqa: BLE001
        wrote = False
    try:
        path = os.path.join(root, "active")
        if int(n) > 0:
            if not same or not wrote:
                os.makedirs(root, exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(str(int(n)))
        elif os.path.isfile(path):
            # 0 == "no active account": drop the pointer (active_account() -> 0)
            os.remove(path)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def account_summary(n: int, *, accounts_root: str | None = None,
                    wc=None, oauth_inspect=None) -> dict:
    """Read-only snapshot of one account for the Manage-account card.

    No network and no subprocess: token/scopes come from
    ``oauth_inspect.inspect_account`` (plaintext keyring / legacy token.json),
    the pending marker from the same report, ``session_running`` from the local
    colab-cli ``sessions.json`` and ``active`` from ``<accounts_root>/active``.
    Returns ``ok=False`` with ``error`` for an invalid number or missing profile.
    """
    try:
        _wc, _oi, _sc = _imports()
        wc = wc or _wc
        oi = oauth_inspect or _oi
        num = _valid_n(n)
        root = os.path.abspath(accounts_root) if accounts_root else os.path.abspath(wc.ACCOUNTS)
        path = _profile_dir(wc, num, root)
        if not os.path.isdir(path):
            return {
                "ok": False, "n": num, "email": "", "directory": path,
                "has_token": False, "pending": False, "token_source": "",
                "scopes": [], "needs_reconnect": False, "session_running": False,
                "session_count": 0, "active": False,
                "error": "account profile not found: %s" % path,
            }
        rep = oi.inspect_account(num, account_dir=path, roots=[root])
        email = rep.get("email") or ""
        if not email:
            try:
                email = oi.read_email(path) or ""
            except Exception:  # noqa: BLE001
                email = ""
        active = _read_active(wc, root)
        session_running, session_count = _session_state(path)
        has_token = bool(rep.get("has_token"))
        return {
            "ok": True,
            "n": num,
            "email": email,
            "directory": path,
            "has_token": has_token,
            "pending": bool(rep.get("pending")),
            # path of the token file; empty when there is no token (a pending
            # marker's directory is not a token source)
            "token_source": (rep.get("source") or "") if has_token else "",
            "scopes": list(rep.get("scopes") or []),
            "needs_reconnect": bool(rep.get("needs_reconnect")),
            "session_running": bool(session_running),
            "session_count": int(session_count),
            "active": bool(active == num),
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "n": n if isinstance(n, int) else 0, "error": "%s: %s" % (type(exc).__name__, exc)}


def revoke_access(n: int, *, accounts_root: str | None = None,
                  revoke_fn=None, clear_token: bool = True) -> dict:
    """Revoke the account's Google grant and clear its local token.

    The profile folder stays (only the token is removed), so the account shows
    "awaiting sign-in" and can be reconnected.  ``revoke_fn(token, url=...,
    timeout=...) -> (ok, detail)`` is injectable for tests.
    """
    out = {"ok": False, "revoked": False, "detail": "", "had_token": False, "n": 0}
    try:
        _wc, _oi, _sc = _imports()
        num = _valid_n(n)
        out["n"] = num
        path = _profile_dir(_wc, num, accounts_root)
        if not os.path.isdir(path):
            out.update(ok=False, detail="account profile not found: %s" % path)
            return out
        tok, src = _read_token(path)
        secret = _token_secret(tok)
        out["had_token"] = bool(secret)
        if not secret:
            if _stored_token_unreadable(path):
                # A token is present but cannot be decoded (corrupt/unknown
                # format).  Do NOT report "no token" and do NOT drop the file:
                # the token may still be valid at Google and clearing it would
                # lose the only chance to revoke it.  Report the problem so the
                # user can revoke manually or re-login.
                out.update(ok=False, revoked=False,
                           detail="stored token is unreadable; cannot revoke automatically")
                return out
            out.update(ok=True, revoked=False, detail="no token to revoke")
            if clear_token:
                _clear_local_token(_wc, path)
                _write_marker(path, email=_email_for(path), n=num)
            return out
        fn = revoke_fn or _post_revoke
        ok, detail = fn(secret, url=REVOKE_URL, timeout=20.0)
        out["detail"] = detail
        if not ok:
            # Keep the token: it may still be valid and the user can retry.
            out.update(ok=False, revoked=False,
                       detail=detail or "Google revoke failed")
            return out
        out.update(ok=True, revoked=True)
        if clear_token:
            _clear_local_token(_wc, path)
            _write_marker(path, email=_email_for(path), n=num)
        return out
    except Exception as exc:  # noqa: BLE001
        out.update(ok=False, revoked=False, detail="%s: %s" % (type(exc).__name__, exc))
        return out


def _remaining_token_accounts(wc, root: str, exclude: int) -> list[int]:
    """Numbers of remaining profiles that hold a token (smallest first).

    Only canonical ``accountN`` (N >= 1) directories count; pending-marker-only
    or tokenless profiles are skipped because they cannot host a Colab session.
    """
    out: list[int] = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for name in names:
        if not name.startswith("account"):
            continue
        try:
            num = int(name[len("account"):])
        except ValueError:
            continue
        if num < 1 or num == exclude or name != "account%d" % num:
            continue
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        tok, _src = _read_token(path)
        if _token_secret(tok):
            out.append(num)
    return sorted(out)


def remove_account(n: int, *, revoke: bool = True, accounts_root: str | None = None,
                   revoke_fn=None, stop_session_fn=None) -> dict:
    """Delete the local profile ``voice/accounts/accountN``.

    Before deleting: stop the account's Colab session (best effort) and, when
    ``revoke`` is true, revoke its Google grant (best effort — the account is
    removed even if Google cannot be reached, and the result says so).

    ``revoke_ok``/``revoke_error`` describe the grant revocation; ``ok`` is
    about the removal itself.  Voices, models and settings are not touched.
    """
    out = {
        "ok": False, "error": "", "revoked": False, "revoke_ok": True,
        "revoke_error": "", "removed_dir": "", "email": "", "was_active": False,
        "new_active": 0, "n": 0,
    }
    try:
        wc, oi, _sc = _imports()
        num = _valid_n(n)
        out["n"] = num
        root = os.path.abspath(accounts_root) if accounts_root else os.path.abspath(wc.ACCOUNTS)
        path = _profile_dir(wc, num, root)
        if not os.path.isdir(path):
            out.update(ok=False, error="account profile not found: %s" % path)
            return out
        email = _email_for(path)
        out["email"] = email
        active = _read_active(wc, root)
        out["was_active"] = bool(active == num)
        if not out["was_active"]:
            out["new_active"] = active  # unchanged: some other account stays active
        # 1) stop the Colab session for this account (best effort, BOUNDED: a
        #    dead session must never make "Remove account" hang for a minute).
        #    Only a locally recorded session is stopped, so an account that was
        #    never used with colab-cli triggers no network/auth at all.  A
        #    custom ``accounts_root`` is never handed to colab-cli (it resolves
        #    profiles from ``colab_runtime.ACCOUNTS``).
        same_root = os.path.abspath(root) == os.path.abspath(getattr(wc, "ACCOUNTS", "") or "")
        if stop_session_fn is not None:
            try:
                stop_session_fn(num)
            except Exception:  # noqa: BLE001
                pass
        elif same_root:
            _busy, n_sessions = _session_state(path)
            if n_sessions > 0:
                try:
                    wc.run_colab(num, ["stop", "-s", getattr(wc, "SESSION", "rvc")],
                                 timeout=15)
                except Exception:  # noqa: BLE001
                    pass
        # 2) revoke the Google grant (best effort)
        if revoke:
            r = revoke_access(num, accounts_root=root, revoke_fn=revoke_fn)
            out["revoked"] = bool(r.get("revoked"))
            out["revoke_ok"] = bool(r.get("ok"))
            if not r.get("ok"):
                out["revoke_error"] = str(r.get("detail") or "revoke failed")
            elif not r.get("had_token"):
                out["revoke_error"] = ""
        # 3) delete the profile directory (never anything outside accounts root).
        #    Recompute the containment from the final path, then rmtree the
        #    RESOLVED directory (a symlink/junction is rejected above, so the
        #    resolved dir is exactly <accounts_root>/accountN).
        real = os.path.realpath(path)
        real_root = os.path.realpath(root)
        if (os.path.normcase(os.path.dirname(real)) != os.path.normcase(real_root)
                or os.path.basename(real) != "account%d" % num
                or os.path.normcase(os.path.realpath(real)) != os.path.normcase(real)):
            raise ValueError("refusing to delete: path escapes the accounts root")
        if os.path.islink(path) or (hasattr(os.path, "isjunction") and os.path.isjunction(path)):
            raise ValueError("refusing to delete: account directory is a link")
        if same_root:
            try:
                wc.clear_failed(num)  # drop failed_until before the rmtree
            except Exception:  # noqa: BLE001
                pass
        try:
            shutil.rmtree(real)
        except OSError as exc:
            out.update(ok=False, error="could not delete %s: %s" % (real, exc))
            return out
        out["removed_dir"] = real
        # 4) fix the active account pointer
        if out["was_active"]:
            rest = _remaining_token_accounts(wc, root, exclude=num)
            new_n = rest[0] if rest else 0
            out["new_active"] = new_n
            _write_active(wc, root, new_n)
        out.update(ok=True, error="")
        return out
    except Exception as exc:  # noqa: BLE001
        out.update(ok=False, error="%s: %s" % (type(exc).__name__, exc))
        return out


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="VirtualLive: manage Google accounts (revoke / remove)")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("list", help="show accounts (read-only)")
    rv = sub.add_parser("revoke", help="revoke Google access and clear the local token")
    rv.add_argument("n", type=int)
    rv.add_argument("--no-clear", action="store_true", help="do not clear the local token")
    rm = sub.add_parser("remove", help="revoke (best effort) and delete the local profile")
    rm.add_argument("n", type=int)
    rm.add_argument("--keep-token", action="store_true", help="do not revoke the Google grant")
    args = ap.parse_args(argv)

    wc, oi, _sc = _imports()
    if args.cmd == "list":
        out = []
        nums = []
        try:
            nums = list(wc.account_numbers())
        except Exception:  # noqa: BLE001
            nums = [a.get("n") for a in wc.list_accounts()]
        for n in nums:
            out.append(account_summary(n, wc=wc, oauth_inspect=oi))
        _print(out)
        return 0
    if args.cmd == "revoke":
        res = revoke_access(args.n, clear_token=not args.no_clear)
        _print(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "remove":
        res = remove_account(args.n, revoke=not args.keep_token)
        _print(res)
        return 0 if res.get("ok") else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
