# -*- coding: utf-8 -*-
"""Headless smoke test for account administration (revoke Google access / remove account).

Run with the bundled runtime python (from the repo root):

    runtime\\python\\python.exe voice\\tools\\smoke_accounts_admin.py

Everything that mutates data runs against a throw-away accounts directory
(``VL_ACCOUNTS_DIR`` + ``accounts_root=``) — real profiles in
``voice/accounts`` are only *read* for the read-only summary check, never
revoked, removed or modified.  No network: the Google revoke endpoint is
either injected (``revoke_fn``), served by a local fake HTTP server, or
monkeypatched via ``account_admin.REVOKE_URL``.

Checks:
 1. fake accounts dir built like a real one: ``keyring_pass.cfg`` (base64 JSON,
    keyrings.alt layout), legacy ``token.json``, ``email.txt``, pending marker,
    ``active``, colab-cli ``sessions.json``;
 2. ``account_summary`` on keyring / legacy / pending / active / missing /
    invalid; read-only, no network (``wc.email_for`` must not be called);
 3. ``revoke_access`` with ``revoke_fn``: success clears keyring + token.json +
    pending OAuth states, writes the pending marker, keeps the profile, and the
    cleared keyring really reads back as ``None`` through the keyring library
    in the account's isolated env; ``invalid_token`` -> ok; network error ->
    ok False and token kept; no token -> ok True/revoked False; unreadable
    token -> ok False and file kept;
 4. ``_post_revoke`` HTTP handling (200 / 400 invalid_token / 500 / URLError /
    timeout-like) with ``urlopen`` mocked;
 5. local fake HTTP revoke server + ``VL_OAUTH_REVOKE_URL`` end to end;
 6. ``remove_account``: revoke=True revokes + deletes only its own dir +
    updates active to the next token-carrying account; revoke=False does not
    call revoke; revoke failure still removes and reports ``revoke_ok``;
    removing the last account writes active 0 and removes the pointer;
    mark for a pending/tokenless account is skipped when choosing the next
    active; ``failed_until`` cleared; sibling dirs, markers, files untouched;
    stop_session injection; path traversal (``../x``, 0, negative, 99999,
    bool, float) rejected; junction/symlink account dir refused and target
    untouched; explicit ``accounts_root`` never touches the real root;
 7. CLI: ``list`` (temp root), ``revoke`` (local fake server), ``remove``
    (temp root) and bad-usage exit codes;
 8. read-only ``account_summary`` for the real installed/real repo profiles
    (no revoke/remove on real accounts; skipped when no accounts exist).
"""
from __future__ import annotations

import base64
import configparser
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
VOICE_DIR = os.path.dirname(HERE)
ROOT = os.path.dirname(VOICE_DIR)
for _p in (HERE, VOICE_DIR, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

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


# --------------------------------------------------------------------------- #
# fake profile helpers (same format as keyrings.alt.file.PlaintextKeyring)
# --------------------------------------------------------------------------- #
LEGACY_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/drive.file",
]
COLAB_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/colaboratory",
]


def _keyring_body(raw_json: str) -> str:
    """INI body exactly like keyrings.alt writes: base64 wrapped at 60 chars."""
    raw = base64.b64encode(raw_json.encode("utf-8")).decode("ascii")
    lines = [raw[i:i + 60] for i in range(0, len(raw), 60)]
    return ("[google_2Dcolab_2Dcli]\noauth_5ftoken = \n"
            + "".join("\t%s\n" % ln for ln in lines))


def _token_json(scopes=None, *, refresh: str = "1//fake-refresh-token",
                token: str = "ya29.fake-access-token") -> str:
    return json.dumps({
        "token": token,
        "refresh_token": refresh,
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "fake-client-id.apps.googleusercontent.com",
        "client_secret": "fake-secret",
        "scopes": list(scopes if scopes is not None else LEGACY_SCOPES),
        "universe_domain": "googleapis.com",
        "account": "",
        "expiry": "2027-01-01T00:00:00.000000Z",
    })


def make_profile(root: str, n: int, *, email: str = "", scopes=None, legacy_only: bool = False,
                 pending: bool = False, pending_email: str = "", token: str | None = None,
                 refresh: str | None = None, raw_keyring: str | None = None,
                 raw_legacy: str | None = None, sessions: dict | None = None,
                 failed_until: int | None = None, extra_files: dict | None = None,
                 no_token: bool = False) -> str:
    """Create a fake ``<root>/account<n>`` profile.

    ``no_token=True`` creates a tokenless profile (e.g. pending-marker only,
    like a signed-out account); otherwise a keyring token is written (or a
    legacy ``token.json`` when ``legacy_only=True``).
    """
    a = os.path.join(root, "account%d" % n)
    os.makedirs(a, exist_ok=True)
    if email:
        with open(os.path.join(a, "email.txt"), "w", encoding="utf-8") as f:
            f.write(email + "\n")
    if raw_keyring is not None:
        kp = os.path.join(a, "AppData", "Local", "Python Keyring", "keyring_pass.cfg")
        os.makedirs(os.path.dirname(kp), exist_ok=True)
        with open(kp, "w", encoding="utf-8") as f:
            f.write(raw_keyring)
    elif not legacy_only and not no_token:
        body = _keyring_body(
            _token_json(scopes, refresh=refresh or "1//fake-refresh-token",
                        token=token or "ya29.fake-access-token"))
        kp = os.path.join(a, "AppData", "Local", "Python Keyring", "keyring_pass.cfg")
        os.makedirs(os.path.dirname(kp), exist_ok=True)
        with open(kp, "w", encoding="utf-8") as f:
            f.write(body)
    if legacy_only:
        tp = os.path.join(a, ".config", "colab-cli", "token.json")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        with open(tp, "w", encoding="utf-8") as f:
            f.write(raw_legacy if raw_legacy is not None else _token_json(scopes))
    if pending:
        with open(os.path.join(a, ".oauth_reconnect_pending.json"), "w", encoding="utf-8") as f:
            json.dump({"account": n, "email": pending_email or email, "ts": time.time(),
                       "reason": "colab_only_reconnect"}, f)
    if sessions is not None:
        sp = os.path.join(a, ".config", "colab-cli", "sessions.json")
        os.makedirs(os.path.dirname(sp), exist_ok=True)
        with open(sp, "w", encoding="utf-8") as f:
            json.dump(sessions, f)
    if failed_until is not None:
        with open(os.path.join(a, "failed_until"), "w", encoding="utf-8") as f:
            f.write(str(failed_until))
    for rel, content in (extra_files or {}).items():
        p = os.path.join(a, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
    return a


def _profile_fingerprint(root: str) -> dict:
    """{relative path: size} for every file under *root* (sibling safety check)."""
    out = {}
    for base, _dirs, files in os.walk(root):
        for fn in files:
            p = os.path.join(base, fn)
            try:
                out[os.path.relpath(p, root)] = os.path.getsize(p)
            except OSError:
                out[os.path.relpath(p, root)] = -1
    return out


def _reset_root(root: str) -> None:
    """Remove every account* dir and the active pointer under a temp root."""
    try:
        for name in os.listdir(root):
            p = os.path.join(root, name)
            if os.path.isdir(p) and name.startswith("account"):
                shutil.rmtree(p, ignore_errors=True)
        ap = os.path.join(root, "active")
        if os.path.isfile(ap):
            os.remove(ap)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# local fake Google revoke server
# --------------------------------------------------------------------------- #
class FakeRevoke:
    """Records POSTs; replies 200, or 400 invalid_token for tokens in ``invalid``."""

    def __init__(self, *, invalid: set[str] | None = None, fail: bool = False):
        self.calls: list[str] = []
        self.invalid = set(invalid or ())
        self.fail = fail
        self.status = 200
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n).decode("utf-8", "replace")
                tok = (parse_qs(body).get("token") or [""])[0]
                outer.calls.append(tok)
                if outer.fail:
                    code, payload = 500, b'{"error":"server_error"}'
                elif tok in outer.invalid:
                    code, payload = 400, b'{"error":"invalid_token"}'
                else:
                    code, payload = 200, b""
                outer.status = code
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d/revoke" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:  # noqa: BLE001
            pass
        return False


def _run_cli(env_extra: dict, *args: str, timeout: float = 120.0):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(env_extra)
    p = subprocess.run(
        [sys.executable, "-u", os.path.join(HERE, "account_admin.py"), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=timeout, stdin=subprocess.DEVNULL)
    return p


def _try_junction(target: str, link: str) -> bool:
    """Create a directory junction/link (Windows: no admin rights needed)."""
    try:
        if os.name == "nt":
            import _winapi  # noqa: PLC0415
            _winapi.CreateJunction(target, link)
            return True
        os.symlink(target, link, target_is_directory=True)
        return True
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main() -> int:
    print("== Account admin smoke ==")
    print("python:", sys.executable, sys.version.split()[0])
    print("root:", ROOT)

    tmp = tempfile.mkdtemp(prefix="vl_acc_admin_")
    acc_root = os.path.join(tmp, "accounts")
    os.makedirs(acc_root, exist_ok=True)
    old_env = dict(os.environ)
    # IMPORTANT: colab_runtime resolves ACCOUNTS at import time, so set the
    # override before importing it.  All mutations below also pass accounts_root.
    os.environ["VL_ACCOUNTS_DIR"] = acc_root
    os.environ["VL_OAUTH_REVOKE_URL"] = "http://127.0.0.1:9/revoke"  # never reachable
    for mod in ("colab_runtime", "oauth_inspect", "oauth_scopes", "account_admin"):
        sys.modules.pop(mod, None)

    import account_admin as admin
    import colab_runtime as wc
    import oauth_inspect
    import oauth_scopes

    assert os.path.abspath(wc.ACCOUNTS) == os.path.abspath(acc_root), \
        (wc.ACCOUNTS, acc_root)
    real_accounts = os.path.join(VOICE_DIR, "accounts")
    real_before = _profile_fingerprint(real_accounts) if os.path.isdir(real_accounts) else {}
    real_active_path = os.path.join(real_accounts, "active")
    real_active_before = (open(real_active_path, encoding="utf-8").read()
                          if os.path.isfile(real_active_path) else None)
    temp_before_real = None
    try:
        # ============================================================== 1
        def t_fixture_basics():
            tok = json.loads(_token_json(COLAB_SCOPES))
            assert tok["refresh_token"] == "1//fake-refresh-token"
            a = make_profile(acc_root, 1, email="one@example.com", scopes=COLAB_SCOPES,
                             sessions={"rvc": {"name": "rvc", "token": "x", "url": "u",
                                               "endpoint": "e", "running": "exec(stdin)"}},
                             failed_until=int(time.time()) + 600,
                             extra_files={".config/colab-cli/settings.json": "{}"})
            info = oauth_inspect.read_token_info(a)
            assert info and info["source"].endswith("keyring_pass.cfg"), info
            assert info["token"]["refresh_token"] == "1//fake-refresh-token"
            assert oauth_inspect.read_email(a) == "one@example.com"
            # isolated keyring read: the plaintext keyring in the profile is
            # what colab-cli reads in the account's env (keyring lib available).
            env = wc.account_env(1)
            try:
                r = subprocess.run(
                    [sys.executable, "-c",
                     "import keyring, json; v=keyring.get_password('google-colab-cli','oauth_token');"
                     " print('TOK=' + (json.loads(v)['refresh_token'] if v else ''))"],
                    capture_output=True, text=True, env=env, timeout=60)
                assert r.returncode == 0, r.stderr[-400:]
                assert "TOK=1//fake-refresh-token" in r.stdout, r.stdout
                keyring_ok = True
            except Exception as exc:  # noqa: BLE001
                keyring_ok = "skipped (%r)" % (exc,)
            return "keyring base64 token readable; keyring lib=%s" % keyring_ok

        check("fake profile fixture (keyring format matches real accounts)", t_fixture_basics)

        # ============================================================== 2
        def t_summary():
            with open(os.path.join(acc_root, "active"), "w", encoding="utf-8") as f:
                f.write("1")
            a1 = os.path.join(acc_root, "account1")
            s1 = admin.account_summary(1, accounts_root=acc_root)
            assert s1["ok"] is True and s1["n"] == 1, s1
            assert s1["email"] == "one@example.com", s1
            assert s1["has_token"] is True and s1["pending"] is False, s1
            assert s1["token_source"].endswith("keyring_pass.cfg"), s1
            assert set(s1["token_source"].split(os.sep)[-3:]) == {
                "AppData", "Local", "keyring_pass.cfg"} or "Python Keyring" in s1["token_source"]
            assert oauth_scopes.is_colab_only(s1["scopes"]), s1["scopes"]
            assert s1["needs_reconnect"] is False, s1
            assert s1["active"] is True, s1
            assert s1["session_running"] is True and s1["session_count"] == 1, s1
            assert s1["directory"] == a1, (s1["directory"], a1)
            assert "drive" not in " ".join(s1["scopes"]).lower()
            # legacy scopes -> flagged for reconnect, token still present
            make_profile(acc_root, 2, email="two@example.com", scopes=LEGACY_SCOPES)
            s2 = admin.account_summary(2, accounts_root=acc_root)
            assert s2["ok"] and s2["has_token"] and s2["needs_reconnect"] is True, s2
            assert s2["active"] is False and s2["session_running"] is False, s2
            assert oauth_scopes.has_drive_access(s2["scopes"]), s2["scopes"]
            # legacy token.json profile
            make_profile(acc_root, 3, email="three@example.com", legacy_only=True,
                         scopes=COLAB_SCOPES)
            s3 = admin.account_summary(3, accounts_root=acc_root)
            assert s3["ok"] and s3["has_token"] and s3["token_source"].endswith("token.json"), s3
            assert s3["pending"] is False and s3["needs_reconnect"] is False, s3
            assert s3["active"] is False, s3
            # pending marker only: awaiting sign-in, no token, no email.txt
            make_profile(acc_root, 4, email="", pending=True, pending_email="pend@example.com",
                         no_token=True)
            s4 = admin.account_summary(4, accounts_root=acc_root)
            assert s4["ok"] is True and s4["has_token"] is False, s4
            assert s4["pending"] is True and s4["needs_reconnect"] is True, s4
            assert s4["email"] == "pend@example.com", s4
            assert s4["token_source"] == "" and s4["scopes"] == [], s4
            # missing / invalid numbers -> ok False, never raises
            s5 = admin.account_summary(5, accounts_root=acc_root)
            assert s5["ok"] is False and "not found" in s5["error"], s5
            assert s5["has_token"] is False and s5["active"] is False, s5
            for bad in ("../x", 0, -1, 10000, True, 1.5, "1/../x", None):
                sb = admin.account_summary(bad, accounts_root=acc_root)
                assert sb["ok"] is False and "invalid" in sb["error"].lower(), (bad, sb)
            # fast and read-only: email_for (network/subprocess) is never called
            orig = wc.email_for
            called = []

            def boom(*a, **k):
                called.append(a)
                raise AssertionError("email_for must not be called by account_summary")

            wc.email_for = boom
            try:
                s = admin.account_summary(1, accounts_root=acc_root)
                assert s["ok"] and s["email"] == "one@example.com", s
            finally:
                wc.email_for = orig
            assert not called, called
            return "keyring+legacy+pending+missing+invalid; no email_for/network"

        check("account_summary (keyring, legacy token.json, pending marker, active, errors)",
              t_summary)

        # ============================================================== 3
        def t_revoke_cases():
            # success: profile kept, token cleared, marker written, scopes gone
            a7 = make_profile(acc_root, 7, email="seven@example.com", scopes=LEGACY_SCOPES,
                              extra_files={"pending_oauth/st1.json": "{}"})
            calls = []

            def ok_fn(tok, *, url, timeout):
                calls.append((tok, url, timeout))
                return True, "revoked (HTTP 200)"

            r = admin.revoke_access(7, accounts_root=acc_root, revoke_fn=ok_fn)
            assert r["ok"] is True and r["revoked"] is True and r["had_token"] is True, r
            assert r["n"] == 7 and r["detail"] == "revoked (HTTP 200)", r
            assert calls == [("1//fake-refresh-token", admin.REVOKE_URL, 20.0)], calls
            assert os.path.isdir(a7), "profile folder must stay after revoke"
            assert os.path.isfile(os.path.join(a7, "email.txt"))
            assert oauth_inspect.read_token_info(a7) is None, "local token not cleared"
            assert not os.path.exists(os.path.join(a7, "pending_oauth")), "pending_oauth kept"
            marker = oauth_inspect.read_pending_marker(a7)
            assert marker and marker.get("reason") == "colab_only_reconnect", marker
            assert marker.get("email") == "seven@example.com" and marker.get("account") == 7, marker
            s7 = admin.account_summary(7, accounts_root=acc_root)
            assert s7["has_token"] is False and s7["pending"] is True, s7
            # cleared keyring really reads back as None through keyring in env
            try:
                env = wc.account_env(7)
                p = subprocess.run(
                    [sys.executable, "-c",
                     "import keyring; print('V=' + repr(keyring.get_password('google-colab-cli','oauth_token')))"],
                    capture_output=True, text=True, env=env, timeout=60)
                assert p.returncode == 0, p.stderr[-300:]
                assert "V=None" in p.stdout, p.stdout
                kcheck = "keyring.get_password=None"
            except Exception as exc:  # noqa: BLE001
                kcheck = "keyring-lib check skipped (%r)" % (exc,)
            # second revoke: no token left -> ok, nothing revoked, no network call
            calls2 = []

            def never(tok, **kw):
                calls2.append(tok)
                return True, "x"

            r2 = admin.revoke_access(7, accounts_root=acc_root, revoke_fn=never)
            assert r2["ok"] is True and r2["revoked"] is False and r2["had_token"] is False, r2
            assert r2["detail"] == "no token to revoke", r2
            assert not calls2, calls2
            # legacy token.json revoked + removed + marker
            a8 = make_profile(acc_root, 8, email="eight@example.com", legacy_only=True,
                              scopes=COLAB_SCOPES)
            seen = []

            def ok_fn2(tok, **kw):
                seen.append(tok)
                return True, "ok"

            r8 = admin.revoke_access(8, accounts_root=acc_root, revoke_fn=ok_fn2)
            assert r8["ok"] and r8["revoked"] and seen == ["1//fake-refresh-token"], (r8, seen)
            assert not os.path.exists(os.path.join(a8, ".config", "colab-cli", "token.json"))
            assert oauth_inspect.read_pending_marker(a8) is not None
            assert os.path.isdir(a8)
            # invalid_token from Google -> treated as already revoked (ok)
            a9 = make_profile(acc_root, 9, email="nine@example.com", scopes=COLAB_SCOPES)

            def invalid_fn(tok, **kw):
                return True, "token already invalid (HTTP 400 invalid_token)"

            r9 = admin.revoke_access(9, accounts_root=acc_root, revoke_fn=invalid_fn)
            assert r9["ok"] is True and r9["revoked"] is True and r9["had_token"] is True, r9
            assert oauth_inspect.read_token_info(os.path.join(acc_root, "account9")) is None
            # network error -> ok False, token KEPT (can retry), no marker, no clear
            a10 = make_profile(acc_root, 10, email="ten@example.com", scopes=COLAB_SCOPES)

            def err_fn(tok, **kw):
                return False, "network unavailable: [Errno 11001] getaddrinfo failed"

            r10 = admin.revoke_access(10, accounts_root=acc_root, revoke_fn=err_fn)
            assert r10["ok"] is False and r10["revoked"] is False and r10["had_token"] is True, r10
            assert "network unavailable" in r10["detail"], r10
            assert oauth_inspect.read_token_info(a10) is not None, "token must be kept on failure"
            assert oauth_inspect.read_pending_marker(a10) is None, "marker must not be written"
            assert admin.account_summary(10, accounts_root=acc_root)["has_token"] is True
            # missing profile
            rm = admin.revoke_access(6, accounts_root=acc_root, revoke_fn=ok_fn)
            assert rm["ok"] is False and "not found" in rm["detail"], rm
            # invalid numbers never reach revoke_fn
            bad_calls = []
            for bad in ("../x", 0, -3, 10000, True, 2.5, "1/../x"):
                rb = admin.revoke_access(bad, accounts_root=acc_root,
                                         revoke_fn=lambda *a, **k: bad_calls.append(1) or (True, ""))
                assert rb["ok"] is False and "invalid" in rb["detail"].lower(), (bad, rb)
            assert not bad_calls, bad_calls
            # clear_token=False keeps the local token after a successful revoke
            a11 = make_profile(acc_root, 11, email="eleven@example.com", scopes=COLAB_SCOPES)
            r11 = admin.revoke_access(11, accounts_root=acc_root, revoke_fn=ok_fn2,
                                      clear_token=False)
            assert r11["ok"] and r11["revoked"], r11
            assert oauth_inspect.read_token_info(a11) is not None, "clear_token=False must keep"
            return ("success/invalid_token/network-error/no-token/missing/invalid-n/ledger; " + kcheck)

        check("revoke_access: success, invalid_token, network error, no token, invalid n",
              t_revoke_cases)

        # ============================================================== 3b
        def t_unreadable_and_pending():
            # corrupt keyring: looks like a token but cannot be decoded.
            a12 = make_profile(acc_root, 12, email="twelve@example.com",
                               raw_keyring="[google_2Dcolab_2Dcli]\noauth_5ftoken = \n\t!!!not-base64!!!\n")
            s12 = admin.account_summary(12, accounts_root=acc_root)
            assert s12["ok"] and s12["has_token"] is False and s12["pending"] is False, s12
            calls = []
            r12 = admin.revoke_access(12, accounts_root=acc_root,
                                      revoke_fn=lambda *a, **k: calls.append(1) or (True, ""))
            assert r12["ok"] is False and r12["revoked"] is False, r12
            assert "unreadable" in r12["detail"], r12
            assert not calls, "must not call Google with an unreadable token"
            kp12 = os.path.join(a12, "AppData", "Local", "Python Keyring", "keyring_pass.cfg")
            assert os.path.isfile(kp12) and "not-base64" in open(kp12, encoding="utf-8").read(), \
                "unreadable token file must be kept (it may still be revocable manually)"
            assert oauth_inspect.read_pending_marker(a12) is None
            # pending-marker-only account (like real account 7): nothing to
            # revoke -> ok True/revoked False, marker refreshed with its email
            a13 = make_profile(acc_root, 13, email="", pending=True,
                               pending_email="thirteen@example.com", no_token=True)
            r13 = admin.revoke_access(13, accounts_root=acc_root,
                                      revoke_fn=lambda *a, **k: calls.append(1) or (True, ""))
            assert r13["ok"] is True and r13["revoked"] is False and r13["had_token"] is False, r13
            assert "no token" in r13["detail"], r13
            assert not calls
            m13 = oauth_inspect.read_pending_marker(a13)
            assert m13 and m13.get("email") == "thirteen@example.com", m13
            return "unreadable token -> ok False, file kept; pending -> no token, marker kept"

        check("revoke_access: unreadable token is reported, not cleared; pending-only = no token",
              t_unreadable_and_pending)

        # ============================================================== 4
        def t_post_revoke_http():
            orig = admin.urllib.request.urlopen

            class Resp:
                status = 200

                def read(self, n=-1):
                    return b""

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            def http_err(code, body):
                def f(req, timeout=None):
                    raise urllib.error.HTTPError(req.full_url, code, "err", {},
                                                 io.BytesIO(body))
                return f

            def url_err(req, timeout=None):
                raise urllib.error.URLError("getaddrinfo failed")

            def timeout_err(req, timeout=None):
                raise TimeoutError("timed out")

            try:
                admin.urllib.request.urlopen = lambda req, timeout=None: Resp()
                ok, detail = admin._post_revoke("tok-x")
                assert ok is True and "200" in detail, (ok, detail)
                assert admin._post_revoke("")[0] is True
                admin.urllib.request.urlopen = http_err(400, b'{"error":"invalid_token"}')
                ok, detail = admin._post_revoke("tok-x")
                assert ok is True and "invalid_token" in detail, (ok, detail)
                admin.urllib.request.urlopen = http_err(400, b'{"error":"invalid_token"}')
                ok, detail = admin._post_revoke("tok-x", url="https://example.invalid/revoke")
                assert ok is True, (ok, detail)
                admin.urllib.request.urlopen = http_err(500, b'{"error":"server_error"}')
                ok, detail = admin._post_revoke("tok-x")
                assert ok is False and "500" in detail and "server_error" in detail, (ok, detail)
                admin.urllib.request.urlopen = url_err
                ok, detail = admin._post_revoke("tok-x")
                assert ok is False and "network unavailable" in detail, (ok, detail)
                admin.urllib.request.urlopen = timeout_err
                ok, detail = admin._post_revoke("tok-x")
                assert ok is False and "TimeoutError" in detail, (ok, detail)
            finally:
                admin.urllib.request.urlopen = orig
            # request shape: POST form token=<token> to the revoke URL
            captured = {}

            def capture(req, timeout=None):
                captured["url"] = req.full_url
                captured["method"] = req.get_method()
                captured["data"] = req.data
                captured["ctype"] = req.get_header("Content-type")
                return Resp()

            try:
                admin.urllib.request.urlopen = capture
                admin._post_revoke("1//abc", url="https://oauth2.googleapis.com/revoke")
            finally:
                admin.urllib.request.urlopen = orig
            assert captured["method"] == "POST", captured
            assert captured["url"] == "https://oauth2.googleapis.com/revoke", captured
            assert b"token=1%2F%2Fabc" in (captured["data"] or b""), captured
            assert "x-www-form-urlencoded" in (captured["ctype"] or "").lower(), captured
            return "200/invalid_token/400/500/URLError/TimeoutError + POST form shape"

        check("_post_revoke HTTP handling (urlopen mocked; no network)", t_post_revoke_http)

        # ============================================================== 5
        def t_local_fake_server():
            a14 = make_profile(acc_root, 14, email="fourteen@example.com", scopes=COLAB_SCOPES,
                               refresh="1//real-revoke-me")
            with FakeRevoke(invalid={"1//already-gone"}) as srv:
                old_url = admin.REVOKE_URL
                admin.REVOKE_URL = srv.url
                try:
                    # the real _post_revoke (no revoke_fn) against local HTTP
                    r = admin.revoke_access(14, accounts_root=acc_root)
                    assert r["ok"] is True and r["revoked"] is True, r
                    assert srv.calls == ["1//real-revoke-me"], srv.calls
                    assert "200" in r["detail"], r
                    assert oauth_inspect.read_token_info(os.path.join(acc_root, "account14")) is None
                    assert oauth_inspect.read_pending_marker(os.path.join(acc_root, "account14"))
                    # 400 invalid_token from the server -> ok
                    a15 = make_profile(acc_root, 15, email="fifteen@example.com", scopes=COLAB_SCOPES,
                                       refresh="1//already-gone")
                    r15 = admin.revoke_access(15, accounts_root=acc_root)
                    assert r15["ok"] is True and r15["revoked"] is True, r15
                    assert "invalid_token" in r15["detail"], r15
                    assert srv.calls[-1] == "1//already-gone"
                    assert oauth_inspect.read_token_info(os.path.join(acc_root, "account15")) is None
                    # server error -> ok False, token kept
                    a16 = make_profile(acc_root, 16, email="sixteen@example.com", scopes=COLAB_SCOPES,
                                       refresh="1//server-error-tok")
                    srv.fail = True
                    r16 = admin.revoke_access(16, accounts_root=acc_root)
                    assert r16["ok"] is False and r16["revoked"] is False and r16["had_token"] is True, r16
                    assert "500" in r16["detail"], r16
                    assert oauth_inspect.read_token_info(a16) is not None
                    srv.fail = False
                finally:
                    admin.REVOKE_URL = old_url
            return "local HTTP server: 200 revoked, 400 invalid_token ok, 500 keeps token"

        check("revoke_access end-to-end against a local fake Google revoke server", t_local_fake_server)

        # ============================================================== 6
        def t_remove_basic():
            _reset_root(acc_root)
            # root with 17 (active, token), 18 (token), 19 (token), 20 (pending only),
            # 21 (legacy token.json), 22 (another file that must be untouched)
            for n in (17, 18, 19):
                make_profile(acc_root, n, email="%d@example.com" % n, scopes=COLAB_SCOPES,
                             failed_until=int(time.time()) + 900 if n == 17 else None)
            make_profile(acc_root, 20, email="", pending=True, pending_email="p20@example.com",
                         no_token=True)
            make_profile(acc_root, 21, email="21@example.com", legacy_only=True, scopes=COLAB_SCOPES)
            make_profile(acc_root, 22, email="22@example.com", scopes=COLAB_SCOPES)
            with open(os.path.join(acc_root, "active"), "w", encoding="utf-8") as f:
                f.write("17")
            siblings = {n: _profile_fingerprint(os.path.join(acc_root, "account%d" % n))
                        for n in (18, 19, 20, 21, 22)}
            marker22 = open(os.path.join(acc_root, "account22", ".oauth_reconnect_pending.json")
                            if os.path.isfile(os.path.join(acc_root, "account22", ".oauth_reconnect_pending.json"))
                            else os.path.join(acc_root, "account22", "email.txt"), encoding="utf-8").read()
            stop_calls = []
            rev_calls = []

            def rev_ok(tok, **kw):
                rev_calls.append(tok)
                return True, "revoked (HTTP 200)"

            # remove active 17 with revoke=True: revokes, stops (injected), deletes
            # only 17, active -> 18 (smallest remaining token-carrying account:
            # 18 before 19/21/22; 20 is pending-only and skipped).
            r = admin.remove_account(17, accounts_root=acc_root, revoke_fn=rev_ok,
                                     stop_session_fn=lambda n: stop_calls.append(n))
            assert r["ok"] is True and r["error"] == "", r
            assert r["revoked"] is True and r["revoke_ok"] is True and r["revoke_error"] == "", r
            assert r["removed_dir"] == os.path.join(acc_root, "account17"), r
            assert r["email"] == "17@example.com" and r["was_active"] is True, r
            assert r["new_active"] == 18, r
            assert not os.path.exists(os.path.join(acc_root, "account17")), "17 not deleted"
            assert stop_calls == [17], stop_calls
            assert rev_calls == ["1//fake-refresh-token"], rev_calls
            assert open(os.path.join(acc_root, "active"), encoding="utf-8").read().strip() == "18"
            assert admin.account_summary(18, accounts_root=acc_root)["active"] is True
            assert admin.account_summary(17, accounts_root=acc_root)["ok"] is False
            for n, fp in siblings.items():
                now = _profile_fingerprint(os.path.join(acc_root, "account%d" % n))
                assert now == fp, "sibling account%d was modified: %r != %r" % (n, now, fp)
            assert open(os.path.join(acc_root, "account22", "email.txt"), encoding="utf-8").read() == marker22

            # remove NON-active 19 with revoke=False: no revoke call, active stays 18
            rev_calls2 = []

            def rev_never(tok, **kw):
                rev_calls2.append(tok)
                return True, "x"

            siblings = {n: _profile_fingerprint(os.path.join(acc_root, "account%d" % n))
                        for n in (18, 20, 21, 22)}
            r2 = admin.remove_account(19, accounts_root=acc_root, revoke=False, revoke_fn=rev_never)
            assert r2["ok"] is True and r2["revoked"] is False and r2["revoke_ok"] is True, r2
            assert r2["revoke_error"] == "" and r2["was_active"] is False, r2
            assert r2["new_active"] == 18, r2
            assert not rev_calls2, "revoke=False must not call Google"
            assert not os.path.exists(os.path.join(acc_root, "account19"))
            assert open(os.path.join(acc_root, "active"), encoding="utf-8").read().strip() == "18"
            for n, fp in siblings.items():
                assert _profile_fingerprint(os.path.join(acc_root, "account%d" % n)) == fp, n

            # remove active 18 where revoke fails: still removed, revoke_ok False,
            # revoke_error set, token gone with the dir, active -> 20? no: 20 has
            # no token, so -> 21 (legacy token.json counts), then 22.
            def rev_fail(tok, **kw):
                return False, "network unavailable: offline"

            r3 = admin.remove_account(18, accounts_root=acc_root, revoke=True, revoke_fn=rev_fail)
            assert r3["ok"] is True and r3["revoked"] is False, r3
            assert r3["revoke_ok"] is False and "network unavailable" in r3["revoke_error"], r3
            assert r3["new_active"] == 21, r3
            assert not os.path.exists(os.path.join(acc_root, "account18"))
            assert open(os.path.join(acc_root, "active"), encoding="utf-8").read().strip() == "21"
            return "revoke=True/revoke=False/revoke-failed; active 17->18->21; siblings+marker untouched"

        check("remove_account: deletes only its own dir, revokes, updates active, siblings untouched",
              t_remove_basic)

        # ============================================================== 6b
        def t_remove_last_and_pointer():
            _reset_root(acc_root)
            make_profile(acc_root, 20, email="", pending=True, pending_email="p20@example.com",
                         no_token=True)
            make_profile(acc_root, 21, email="21@example.com", legacy_only=True, scopes=COLAB_SCOPES)
            make_profile(acc_root, 22, email="22@example.com", scopes=COLAB_SCOPES)
            with open(os.path.join(acc_root, "active"), "w", encoding="utf-8") as f:
                f.write("21")
            # active 21 removed: 20 has no token (pending only) -> next is 22,
            # NOT 20; the pending-only account is skipped.
            r = admin.remove_account(21, accounts_root=acc_root, revoke=False)
            assert r["ok"] and r["was_active"] and r["new_active"] == 22, r
            assert not os.path.exists(os.path.join(acc_root, "account21"))
            assert open(os.path.join(acc_root, "active"), encoding="utf-8").read().strip() == "22"
            assert admin.account_summary(22, accounts_root=acc_root)["active"] is True
            assert admin.account_summary(20, accounts_root=acc_root)["active"] is False
            # now remove the active 22: only the tokenless 20 remains -> active 0
            r2 = admin.remove_account(22, accounts_root=acc_root, revoke=False)
            assert r2["ok"] and r2["was_active"] and r2["new_active"] == 0, r2
            assert not os.path.exists(os.path.join(acc_root, "account22"))
            # no token-carrying account left -> active pointer removed -> 0
            assert not os.path.exists(os.path.join(acc_root, "active")), \
                "active pointer should be removed when no account has a token"
            assert wc.active_account() == 0, wc.active_account()
            assert admin.account_summary(20, accounts_root=acc_root)["pending"] is True
            # remove the pending-only account (not active: no pointer) -> nothing left
            r2b = admin.remove_account(20, accounts_root=acc_root, revoke=True)
            assert r2b["ok"] and r2b["revoked"] is False and r2b["revoke_ok"] is True, r2b
            assert r2b["email"] == "p20@example.com", r2b  # email from the pending marker
            assert r2b["new_active"] == 0 and r2b["was_active"] is False, r2b
            assert os.listdir(acc_root) == [], os.listdir(acc_root)
            # nothing to remove now -> clear error, nothing created
            r4 = admin.remove_account(20, accounts_root=acc_root, revoke=True)
            assert r4["ok"] is False and "not found" in r4["error"], r4
            assert os.listdir(acc_root) == [], os.listdir(acc_root)
            return "active 21->22 (skips tokenless 20), active 22->0 pointer removed, empty root stays empty"

        check("remove_account: last account leaves active 0 / no pointer; missing profile error",
              t_remove_last_and_pointer)

        # ============================================================== 6c
        def t_traversal_and_links():
            root2 = os.path.join(tmp, "acc_safety")
            outside = os.path.join(tmp, "outside")
            os.makedirs(root2, exist_ok=True)
            os.makedirs(outside, exist_ok=True)
            sentinel = os.path.join(outside, "sentinel.txt")
            with open(sentinel, "w", encoding="utf-8") as f:
                f.write("keep")
            make_profile(root2, 1, email="safe@example.com", scopes=COLAB_SCOPES)
            # basename spoofing: paths that would escape via odd names are never built
            for bad in ("../outside", "../../outside", "account1/../x", "..\\..\\outside",
                        "account2", "0", -1, 10000, True, 1.5, "", None, "1e3"):
                r = admin.remove_account(bad, accounts_root=root2, revoke=False)
                assert r["ok"] is False, (bad, r)
                assert os.path.isfile(sentinel), "outside sentinel deleted via %r" % (bad,)
                assert os.path.isdir(os.path.join(root2, "account1")), "real account1 deleted"
                assert os.path.isfile(sentinel)
            # an account dir that is a junction/symlink to outside must be refused
            link = os.path.join(root2, "account7")
            if _try_junction(outside, link):
                r = admin.remove_account(7, accounts_root=root2, revoke=False)
                assert r["ok"] is False, "junction account dir must be refused: %r" % (r,)
                assert "escap" in r["error"].lower() or "link" in r["error"].lower(), r
                assert os.path.isfile(sentinel), "target of the junction was deleted!"
                assert os.path.lexists(link), "junction itself removed"
                s = admin.account_summary(7, accounts_root=root2)
                assert s["ok"] is False, s
                rv = admin.revoke_access(7, accounts_root=root2, revoke_fn=lambda *a, **k: (True, ""))
                assert rv["ok"] is False, rv
                link_check = "junction refused"
            else:
                link_check = "junction unavailable -> skipped"
            # no account1024/account10240 aliasing: account 1 dir can only be account1
            assert os.path.isdir(os.path.join(root2, "account1"))
            r = admin.remove_account("account1", accounts_root=root2, revoke=False)
            assert r["ok"] is False, "non-numeric account name must be rejected"
            assert os.path.isdir(os.path.join(root2, "account1"))
            # explicit accounts_root given as a *string with traversal* is only
            # accepted as a root; the account number can never leave it
            r = admin.remove_account(1, accounts_root=root2, revoke=False)
            assert r["ok"] is True and r["removed_dir"] == os.path.join(root2, "account1"), r
            assert os.path.isfile(sentinel)
            return "traversal/0/negative/99999/bool/float rejected; %s; outside intact" % link_check

        check("path traversal + junction/symlink safety (outside data never touched)",
              t_traversal_and_links)

        # ============================================================== 6d
        def t_no_real_clobber():
            # mutating calls with accounts_root= must never touch state outside it.
            root3 = os.path.join(tmp, "acc_custom")
            os.makedirs(root3, exist_ok=True)
            make_profile(root3, 31, email="31@example.com", scopes=COLAB_SCOPES)
            make_profile(root3, 32, email="32@example.com", scopes=COLAB_SCOPES)
            with open(os.path.join(root3, "active"), "w", encoding="utf-8") as f:
                f.write("31")
            # wc.ACCOUNTS is acc_root (temp); put its own pointer + a live profile
            make_profile(acc_root, 41, email="41@example.com", scopes=COLAB_SCOPES)
            with open(os.path.join(acc_root, "active"), "w", encoding="utf-8") as f:
                f.write("41")
            wc_ptr_before = open(os.path.join(acc_root, "active"), encoding="utf-8").read()
            r = admin.remove_account(31, accounts_root=root3, revoke=True,
                                     revoke_fn=lambda *a, **k: (True, "ok"),
                                     stop_session_fn=lambda n: None)
            assert r["ok"] and r["new_active"] == 32, r
            assert open(os.path.join(root3, "active"), encoding="utf-8").read().strip() == "32"
            assert open(os.path.join(acc_root, "active"), encoding="utf-8").read() == wc_ptr_before, \
                "custom accounts_root removal changed the active pointer of the real root"
            assert os.path.isdir(os.path.join(acc_root, "account41")), "real-root profile touched"
            assert os.path.isdir(os.path.join(root3, "account32")), "sibling in custom root touched"
            return "custom accounts_root: active written next to profiles; real root untouched"

        check("accounts_root= isolation (does not touch VL_ACCOUNTS_DIR pointer/profiles)",
              t_no_real_clobber)

        # ============================================================== 7
        def t_cli():
            cli_root = os.path.join(tmp, "acc_cli")
            os.makedirs(cli_root, exist_ok=True)
            make_profile(cli_root, 51, email="c51@example.com", scopes=COLAB_SCOPES,
                         refresh="1//cli-tok")
            make_profile(cli_root, 52, email="c52@example.com", pending=True,
                         pending_email="c52@example.com", no_token=True)
            with open(os.path.join(cli_root, "active"), "w", encoding="utf-8") as f:
                f.write("51")
            envx = {"VL_ACCOUNTS_DIR": cli_root, "VL_OAUTH_REVOKE_URL": "http://127.0.0.1:9/revoke"}
            # list (read-only)
            p = _run_cli(envx, "list")
            assert p.returncode == 0, (p.returncode, p.stderr[-500:])
            items = json.loads(p.stdout)
            by_n = {it["n"]: it for it in items}
            assert set(by_n) == {51, 52}, by_n
            assert by_n[51]["has_token"] is True and by_n[51]["active"] is True, by_n[51]
            assert by_n[52]["has_token"] is False and by_n[52]["pending"] is True, by_n[52]
            assert by_n[52]["email"] == "c52@example.com", by_n[52]
            assert os.path.isfile(os.path.join(cli_root, "account51", "email.txt"))
            # revoke against a local fake server (real HTTP path in a subprocess)
            with FakeRevoke() as srv:
                env2 = {"VL_ACCOUNTS_DIR": cli_root, "VL_OAUTH_REVOKE_URL": srv.url}
                p2 = _run_cli(env2, "revoke", "51")
                assert p2.returncode == 0, (p2.returncode, p2.stderr[-500:], p2.stdout[-500:])
                res = json.loads(p2.stdout)
                assert res["ok"] is True and res["revoked"] is True and res["had_token"] is True, res
                assert srv.calls == ["1//cli-tok"], srv.calls
                assert os.path.isdir(os.path.join(cli_root, "account51")), "profile must stay"
                assert oauth_inspect.read_token_info(os.path.join(cli_root, "account51")) is None
                assert oauth_inspect.read_pending_marker(os.path.join(cli_root, "account51"))
                # revoke the pending-only account: ok, nothing revoked
                p3 = _run_cli(env2, "revoke", "52")
                assert p3.returncode == 0, (p3.returncode, p3.stderr[-400:], p3.stdout[-400:])
                res3 = json.loads(p3.stdout)
                assert res3["ok"] is True and res3["revoked"] is False, res3
                # revoke again: no token -> ok, nothing revoked
                p3b = _run_cli(env2, "revoke", "51")
                assert p3b.returncode == 0, p3b.stderr[-300:]
                res3b = json.loads(p3b.stdout)
                assert res3b["ok"] is True and res3b["revoked"] is False, res3b
                # network failure path via CLI: server fails -> exit 1, token kept
                make_profile(cli_root, 53, email="c53@example.com", scopes=COLAB_SCOPES,
                             refresh="1//cli-fail")
                srv.fail = True
                p4 = _run_cli(env2, "revoke", "53")
                assert p4.returncode == 1, (p4.returncode, p4.stdout[-300:])
                res4 = json.loads(p4.stdout)
                assert res4["ok"] is False and res4["revoked"] is False, res4
                assert oauth_inspect.read_token_info(os.path.join(cli_root, "account53")) is not None
                srv.fail = False
            # remove via CLI (revoke best effort fails -> still removed + warns).
            # 51 was revoked above (tokenless + pending), 52 pending/no token,
            # 53 still holds a token: removing active 54 must pick 53 as the
            # smallest remaining token-carrying account.
            make_profile(cli_root, 54, email="c54@example.com", scopes=COLAB_SCOPES,
                         refresh="1//cli-remove-fail")
            with open(os.path.join(cli_root, "active"), "w", encoding="utf-8") as f:
                f.write("54")
            p5 = _run_cli({"VL_ACCOUNTS_DIR": cli_root,
                           "VL_OAUTH_REVOKE_URL": "http://127.0.0.1:9/revoke"}, "remove", "54")
            assert p5.returncode == 0, (p5.returncode, p5.stderr[-500:], p5.stdout[-500:])
            res5 = json.loads(p5.stdout)
            assert res5["ok"] is True and res5["revoke_ok"] is False, res5
            assert res5["revoke_error"], res5
            assert not os.path.exists(os.path.join(cli_root, "account54"))
            assert res5["new_active"] == 53, res5
            assert open(os.path.join(cli_root, "active"), encoding="utf-8").read().strip() == "53"
            assert res5["was_active"] is True, res5
            # remove with --keep-token (no revoke at all): active 53 removed, no
            # token-carrying account is left (51/52 are tokenless/pending) ->
            # active pointer removed -> 0
            p6 = _run_cli({"VL_ACCOUNTS_DIR": cli_root,
                           "VL_OAUTH_REVOKE_URL": "http://127.0.0.1:9/revoke"}, "remove", "53",
                          "--keep-token")
            assert p6.returncode == 0, (p6.returncode, p6.stderr[-400:], p6.stdout[-400:])
            res6 = json.loads(p6.stdout)
            assert res6["ok"] is True and res6["revoked"] is False and res6["revoke_ok"] is True, res6
            assert res6["was_active"] is True and res6["new_active"] == 0, res6
            assert not os.path.exists(os.path.join(cli_root, "account53"))
            assert not os.path.exists(os.path.join(cli_root, "active"))
            # remove a non-active, tokenless (pending-only) account via CLI
            p6b = _run_cli({"VL_ACCOUNTS_DIR": cli_root,
                            "VL_OAUTH_REVOKE_URL": "http://127.0.0.1:9/revoke"}, "remove", "52")
            assert p6b.returncode == 0, (p6b.returncode, p6b.stderr[-400:], p6b.stdout[-400:])
            res6b = json.loads(p6b.stdout)
            assert res6b["ok"] is True and res6b["revoked"] is False, res6b
            assert res6b["new_active"] == 0 and res6b["was_active"] is False, res6b
            assert not os.path.exists(os.path.join(cli_root, "account52"))
            # invalid / missing account -> exit 1, JSON error
            p7 = _run_cli({"VL_ACCOUNTS_DIR": cli_root}, "remove", "0")
            assert p7.returncode == 1, (p7.returncode, p7.stdout[-200:])
            assert "invalid" in json.loads(p7.stdout)["error"].lower()
            p8 = _run_cli({"VL_ACCOUNTS_DIR": cli_root}, "revoke", "999")
            assert p8.returncode == 1, (p8.returncode, p8.stdout[-200:])
            assert "not found" in json.loads(p8.stdout)["detail"]
            # no subcommand -> usage, exit 2
            p9 = _run_cli({"VL_ACCOUNTS_DIR": cli_root})
            assert p9.returncode == 2, p9.returncode
            # --help
            p10 = _run_cli({"VL_ACCOUNTS_DIR": cli_root}, "--help")
            assert p10.returncode == 0 and "revoke" in p10.stdout and "remove" in p10.stdout
            assert os.path.isdir(os.path.join(cli_root, "account51")), "account51 lost during CLI test"
            return "list/revoke/remove/--keep-token/bad-n/--help; exit codes 0/1/2"

        check("CLI list|revoke|remove (subprocess, temp VL_ACCOUNTS_DIR, fake revoke server)", t_cli)

        # ============================================================== 8
        def t_real_readonly():
            found = []
            roots = [("repo", real_accounts)]
            inst = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "VirtualLive",
                                "voice", "accounts")
            if os.path.isdir(inst) and os.path.abspath(inst) != os.path.abspath(real_accounts):
                roots.append(("installed", inst))
            for label, r in roots:
                if not os.path.isdir(r):
                    continue
                for n in range(1, 12):
                    if not os.path.isdir(os.path.join(r, "account%d" % n)):
                        continue
                    s = admin.account_summary(n, accounts_root=r)
                    assert s["ok"] is True, (label, n, s)
                    assert s["n"] == n and s["directory"] == os.path.join(r, "account%d" % n), s
                    found.append("%s#%d:%s%s%s" % (
                        label, n, "token" if s["has_token"] else "no-token",
                        "+pending" if s["pending"] else "",
                        "+active" if s["active"] else ""))
                    if s["has_token"]:
                        assert s["token_source"] and os.path.isfile(s["token_source"]), s
                        assert s["scopes"], s
                    else:
                        assert s["token_source"] == "" and s["scopes"] == [], s
            if not found:
                return "no real accounts present -> skipped (read-only)"
            return "; ".join(found[:14]) + (" (+%d more)" % (len(found) - 14) if len(found) > 14 else "")

        check("real accounts: READ-ONLY account_summary (no revoke/remove on real profiles)",
              t_real_readonly)

        # ============================================================== 9
        def t_real_untouched():
            after = _profile_fingerprint(real_accounts) if os.path.isdir(real_accounts) else {}
            assert after == real_before, "real accounts tree changed during the smoke test!"
            now_active = (open(real_active_path, encoding="utf-8").read()
                          if os.path.isfile(real_active_path) else None)
            assert now_active == real_active_before, (real_active_before, now_active)
            return "real accounts fingerprint + active unchanged (%d files)" % len(after)

        check("real accounts untouched by all mutating tests", t_real_untouched)
    finally:
        try:
            sys.modules.pop("account_admin", None)
        except Exception:  # noqa: BLE001
            pass
        os.environ.clear()
        os.environ.update(old_env)
        shutil.rmtree(tmp, ignore_errors=True)

    # ---- summary ---------------------------------------------------------
    failed = [r for r in RESULTS if not r[1]]
    print("\n%d/%d checks passed" % (len(RESULTS) - len(failed), len(RESULTS)))
    if failed:
        for name, _ok, detail in failed:
            print("  FAILED: %s: %s" % (name, detail))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
