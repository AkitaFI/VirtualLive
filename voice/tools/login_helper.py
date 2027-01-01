# -*- coding: utf-8 -*-
"""OAuth login helper for an additional Google account (colab-cli) — Windows/macOS/Linux.

Uses the loopback redirect (http://localhost:<port>/) so the flow completes in
the user's normal browser without copy-pasting codes, stores the OAuth token in
the account's own plaintext keyring file (voice/accounts/accountN/) and writes
email.txt.

The requested Google permissions are **Colab only** — see
``voice/tools/oauth_scopes.py``: ``openid``,
``userinfo.email`` and ``colaboratory``.  No Google Drive, profile or
cloud-platform scope is requested.

``--revoke-old`` is used by the Install tab's "Reconnect Google (Colab only)"
action: it first revokes the account's existing Google grant, removes the old
local token and writes a reconnect-pending marker, then runs the reduced-scope
flow.  The marker is cleared only after the new token is saved.

Run with an interpreter that has colab_cli + google-auth-oauthlib (the bundled
runtime python in the installed build, or the legacy voice/pycolab venv in a
dev checkout):

    runtime/python/python.exe voice/tools/login_helper.py --account 2 --port 18765
    runtime/python/python.exe voice/tools/login_helper.py --account 2 --port 18765 --revoke-old
    voice/pycolab/Scripts/python.exe voice/tools/login_helper.py --account 2 --port 18765

Prints AUTH_URL: <url>, then LOGIN_OK: <email> (or LOGIN_ERROR/LOGIN_TIMEOUT).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import oauth_inspect  # noqa: E402
import oauth_scopes  # noqa: E402

IS_WIN = os.name == "nt"

#: Google's token revocation endpoint (RFC 7009).  Revoking the refresh token
#: also revokes the whole grant (all scopes) for this user + OAuth client.
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
KEYRING_SERVICE = "google-colab-cli"
KEYRING_USER = "oauth_token"

#: Exact list requested from Google (Colab only).  There is deliberately no
#: second/fallback list and no ``colab_cli.auth.PUBLIC_SCOPES`` import: that
#: list also contains ``drive.file``, ``userinfo.profile`` and
#: ``cloud-platform``, which VirtualLive neither requests nor uses.
COLAB_SCOPES: list[str] = oauth_scopes.COLAB_SCOPES


def requested_scopes() -> list[str]:
    """Scopes VirtualLive requests from Google (Colab only; never Drive)."""
    return list(COLAB_SCOPES)


def build_flow(cfg: dict, redirect: str):
    """Create the installed-app OAuth flow with VirtualLive's reduced scopes.

    ``from_client_config`` builds a ``requests_oauthlib.OAuth2Session`` with
    ``scope=requested_scopes()`` and PKCE disabled on the session; the
    installed-app flow adds the PKCE ``code_challenge`` itself and passes the
    verifier to the token exchange.  No scope list other than
    ``requested_scopes()`` is ever supplied here.
    """
    from google_auth_oauthlib.flow import InstalledAppFlow  # noqa: PLC0415

    flow = InstalledAppFlow.from_client_config(cfg, requested_scopes())
    flow.redirect_uri = redirect
    return flow


def build_auth_url(flow, email: str = "") -> tuple[str, str]:
    """Authorization URL with offline access + consent (no incremental grants).

    ``prompt=consent`` makes Google show the consent screen and issue a refresh
    token.  ``include_granted_scopes`` is intentionally NOT sent: we do not ask
    Google to merge previously granted scopes back into the request.
    """
    kw = {"access_type": "offline", "prompt": "consent"}
    if email:
        kw["login_hint"] = email
    return flow.authorization_url(**kw)


def revoke_grant(token: str, *, url: str = REVOKE_URL, timeout: float = 20.0) -> tuple[bool, str]:
    """Revoke an OAuth token/grant at Google.

    Returns ``(ok, detail)``; never raises.  An ``invalid_token`` response means
    the token is already invalid/revoked, so there is no old grant left and the
    caller may safely continue.
    """
    if not token:
        return True, "no token to revoke"
    data = urllib.parse.urlencode({"token": token}).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(400).decode("utf-8", "replace").strip()
            return True, "HTTP %s %s" % (r.status, body)
    except urllib.error.HTTPError as e:
        try:
            body = e.read(400).decode("utf-8", "replace").strip()
        except Exception:  # noqa: BLE001
            body = ""
        if e.code == 400 and "invalid_token" in body:
            return True, "token already invalid (HTTP 400 invalid_token)"
        return False, "HTTP %s %s" % (e.code, body or e.reason)
    except Exception as e:  # noqa: BLE001
        return False, repr(e)


def _existing_token(wc, keyring, account: int) -> str:
    """Current access/refresh token for the account (keyring first, then legacy).

    The account's isolated keyring env must already be applied (``account_env``)
    so the plaintext keyring inside the profile is read, never the system one.
    """
    raw = ""
    try:
        raw = keyring.get_password(KEYRING_SERVICE, KEYRING_USER) or ""
    except Exception:  # noqa: BLE001
        raw = ""
    if raw:
        try:
            tok = json.loads(raw)
            if isinstance(tok, dict):
                return str(tok.get("refresh_token") or tok.get("token") or "")
        except Exception:  # noqa: BLE001
            pass
    info = oauth_inspect.read_token_info(wc.account_dir(int(account)))
    if info:
        tok = info.get("token") or {}
        return str(tok.get("refresh_token") or tok.get("token") or "")
    return ""


def _existing_scopes(wc, keyring, account: int) -> list[str]:
    """Scopes currently stored for the account (local, no network)."""
    raw = ""
    try:
        raw = keyring.get_password(KEYRING_SERVICE, KEYRING_USER) or ""
    except Exception:  # noqa: BLE001
        raw = ""
    tok = None
    if raw:
        try:
            tok = json.loads(raw)
        except Exception:  # noqa: BLE001
            tok = None
    if not isinstance(tok, dict):
        info = oauth_inspect.read_token_info(wc.account_dir(int(account)))
        tok = (info or {}).get("token") or {}
    raw_scopes = tok.get("scopes")
    if raw_scopes is None:
        raw_scopes = tok.get("scope")
    return oauth_scopes.normalize_scopes(raw_scopes)


def _drop_local_token(wc, keyring, account: int) -> None:
    """Delete the local token after its Google grant was revoked."""
    try:
        keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
    except Exception:  # noqa: BLE001
        pass
    # Legacy plaintext token file and stale pending OAuth states from old scopes.
    try:
        os.remove(os.path.join(wc.account_dir(account), ".config", "colab-cli", "token.json"))
    except OSError:
        pass
    try:
        import shutil  # noqa: PLC0415
        shutil.rmtree(os.path.join(wc.account_dir(account), "pending_oauth"), ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass


def store_credentials(keyring, flow, token: dict) -> str:
    """Persist the freshly fetched credentials with a *list* of scopes.

    ``requests-oauthlib`` puts the space-separated ``scope`` string into
    ``session.scope``; google-auth then treats every character as a scope when
    refreshing.  Normalising to a list keeps ``creds.refresh()`` and later
    colab-cli runs (which reload the token) working.
    """
    granted = oauth_scopes.normalize_scopes(token.get("scope") or "")
    flow.oauth2session.scope = granted or requested_scopes()
    creds = flow.credentials
    keyring.set_password(KEYRING_SERVICE, KEYRING_USER, creds.to_json())
    return creds.to_json()


def fetch_email(creds, fallback: str = "") -> str:
    """Address of the signed-in account via tokeninfo (best effort)."""
    try:
        q = urllib.parse.urlencode({"access_token": creds.token})
        with urllib.request.urlopen("https://oauth2.googleapis.com/tokeninfo?" + q,
                                    timeout=15) as r:
            email = json.loads(r.read().decode()).get("email", "")
            if email:
                return email
    except Exception:  # noqa: BLE001
        pass
    try:
        from google.auth.transport.requests import Request  # noqa: PLC0415
        creds.refresh(Request())
        q = urllib.parse.urlencode({"access_token": creds.token})
        with urllib.request.urlopen("https://oauth2.googleapis.com/tokeninfo?" + q,
                                    timeout=15) as r:
            email = json.loads(r.read().decode()).get("email", "")
    except Exception as e:  # noqa: BLE001
        print("WARN whoami: %r" % (e,), flush=True)
        email = ""
    return email or fallback


def _root() -> str:
    """voice/ directory (the module lives in voice/tools/)."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _find_colab_cli() -> str:
    """Directory of the colab_cli package: import first, then known locations.

    Installed builds put colab_cli into the bundled runtime python, so a plain
    ``import colab_cli`` works there; a dev checkout may only have the legacy
    voice/pycolab venv whose site-packages is found by walking the venv.
    """
    try:
        spec = importlib.util.find_spec("colab_cli")
    except Exception:  # noqa: BLE001
        spec = None
    if spec is not None:
        if spec.submodule_search_locations:
            for p in spec.submodule_search_locations:
                if os.path.isdir(p):
                    return p
        if spec.origin and os.path.isfile(spec.origin):
            return os.path.dirname(spec.origin)
    here = _root()
    cands = [
        os.path.join(here, "pycolab", "Lib", "site-packages", "colab_cli"),
        os.path.join(here, "pycolab", "lib", "python3.11", "site-packages", "colab_cli"),
        os.path.join(here, "pycolab", "lib", "python3.12", "site-packages", "colab_cli"),
        os.path.join(os.path.dirname(here), "runtime", "python", "Lib", "site-packages", "colab_cli"),
    ]
    for c in cands:
        if os.path.isdir(c):
            return c
    # glob the venv site-packages for any pythonX.Y directory (macOS/Linux/Windows)
    for base in (os.path.join(here, "pycolab"), os.path.join(os.path.dirname(here), "runtime", "python")):
        for pattern in ("Lib/site-packages", "lib/python*/site-packages"):
            import glob
            for sp in glob.glob(os.path.join(base, pattern)):
                c = os.path.join(sp, "colab_cli")
                if os.path.isdir(c):
                    return c
    return ""


def find_config() -> dict:
    """OAuth client config for colab-cli's installed-app flow.

    Resolution: the ``colab_cli`` package data (``oauth_config.json``, found
    whether the package is a normal directory or a namespace/module layout),
    then ``~/.colab-cli-oauth-config.json``.  The client id/secret and token
    endpoint stay colab-cli's own installed-app client; only the requested
    scope list is overridden by this helper.
    """
    pkg = _find_colab_cli()
    cands = []
    if pkg:
        cands.append(os.path.join(pkg, "oauth_config.json"))
    # Fallback for package layouts where _find_colab_cli() could not give a
    # filesystem directory (e.g. colab_cli installed as a single module or a
    # zip/namespace package): ask importlib.resources for the bundled config.
    try:
        import importlib.resources as _res  # noqa: PLC0415
        try:
            ref = _res.files("colab_cli").joinpath("oauth_config.json")
        except Exception:  # noqa: BLE001
            ref = None
        if ref is not None and ref.is_file():
            return json.loads(ref.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    cands.append(os.path.expanduser("~/.colab-cli-oauth-config.json"))
    for c in cands:
        if os.path.isfile(c):
            with open(c, encoding="utf-8") as f:
                return json.load(f)
    raise FileNotFoundError("oauth_config.json not found (colab_cli не установлен?)")


class Cb(BaseHTTPRequestHandler):
    code = None
    state = None
    error = None
    event = threading.Event()

    def log_message(self, *a):
        pass

    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        Cb.error = (q.get("error") or [None])[0]
        Cb.code = (q.get("code") or [None])[0]
        Cb.state = (q.get("state") or [None])[0]
        ok = bool(Cb.code and not Cb.error)
        body = (
            "<html><head><meta charset=utf-8><title>VirtualLive — вход в Google</title></head>"
            "<body style='font-family:Segoe UI,Helvetica,Arial,sans-serif;background:#14161a;color:#e8eaed;padding:40px'>"
            + ("<h2 style='color:#7ee787'>Готово ✅</h2><p>Google-аккаунт подключён к VirtualLive. Вкладку можно закрыть.</p>"
               if ok else "<h2 style='color:#ff7b72'>Ошибка входа</h2><p>%s</p>" % (Cb.error or "нет кода"))
            + "</body></html>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        Cb.event.set()


def main() -> int:
    ap = argparse.ArgumentParser(description="VirtualLive: вход в Google-аккаунт для Colab (loopback OAuth)")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--port", type=int, default=18765)
    ap.add_argument("--email", default="")
    ap.add_argument("--wait", type=int, default=600)
    ap.add_argument("--revoke-old", action="store_true",
                    help="revoke the existing Google grant, drop the old local token, "
                         "then sign in again with the reduced Colab-only scopes")
    ap.add_argument("--force-revoke", action="store_true",
                    help="with --revoke-old: revoke even when the stored token already "
                         "has only the reduced Colab scopes")
    args = ap.parse_args()
    # Account profiles are 1..9999 (account0/negative would create bogus
    # directories and could escape the intended naming scheme).
    if args.account < 1 or args.account > 9999:
        print("LOGIN_ERROR: invalid account number %r (must be 1..9999)" % (args.account,),
              flush=True)
        return 7

    voice_dir = _root()
    if voice_dir not in sys.path:
        sys.path.insert(0, voice_dir)
    try:
        import colab_runtime as wc  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        print("LOGIN_ERROR: colab_runtime import failed: %r" % (e,), flush=True)
        return 5

    a = wc.ensure_account_dir(args.account)
    marker_written = False
    if args.revoke_old:
        # The keyring backend is selected from the env, and account_env() must be
        # applied before the import/pick, so read and act on the old grant here.
        os.environ.update(wc.account_env(args.account))
        try:
            import keyring  # noqa: PLC0415
        except Exception as e:  # noqa: BLE001
            print("LOGIN_ERROR: keyring import failed: %r" % (e,), flush=True)
            return 5
        old_scopes = _existing_scopes(wc, keyring, args.account)
        old = _existing_token(wc, keyring, args.account)
        print("OLD_SCOPES: " + (" ".join(old_scopes) or "<none>"), flush=True)
        if old and old_scopes and oauth_scopes.is_colab_only(old_scopes) and not args.force_revoke:
            # Already Colab-only: there is no old permission to drop, so do not
            # invalidate a working token.  The fresh sign-in (prompt=consent)
            # overwrites the keyring entry on success; if the user cancels, the
            # account keeps working with its existing token.
            print("REVOKE_OLD: skipped (token already has only the Colab-only scopes; "
                  "use --force-revoke to force)", flush=True)
        else:
            ok, detail = revoke_grant(old)
            print("REVOKE_OLD: %s (%s)" % ("ok" if ok else "FAILED", detail), flush=True)
            if not ok:
                # Never proceed without revoking the old grant: a reduced-scope
                # sign-in would leave the Drive permission in place and mislead the
                # user.  The old token is kept, so the account keeps working.
                print("LOGIN_ERROR: could not revoke the old Google grant: %s" % detail,
                      flush=True)
                return 6
            oauth_inspect.write_pending_marker(a, email=args.email, n=args.account)
            marker_written = True
            _drop_local_token(wc, keyring, args.account)
            print("OLD_TOKEN_DROPPED account=%d" % args.account, flush=True)
    else:
        os.environ.update(wc.account_env(args.account))

    import keyring

    scopes = requested_scopes()
    print("SCOPES: " + " ".join(scopes), flush=True)

    cfg = find_config()
    redirect = "http://localhost:%d/" % args.port
    flow = build_flow(cfg, redirect)
    auth_url, state = build_auth_url(flow, args.email)
    # persist PKCE verifier for old tabs
    pend_dir = os.path.join(a, "pending_oauth")
    os.makedirs(pend_dir, exist_ok=True)
    with open(os.path.join(pend_dir, state + ".json"), "w", encoding="utf-8") as f:
        json.dump({"state": state, "verifier": flow.code_verifier, "redirect": redirect, "ts": time.time()}, f)

    srv = HTTPServer(("127.0.0.1", args.port), Cb)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("AUTH_URL: " + auth_url, flush=True)
    print("REDIRECT: " + redirect, flush=True)
    if not Cb.event.wait(timeout=args.wait):
        print("LOGIN_TIMEOUT", flush=True)
        srv.shutdown()
        return 2
    srv.shutdown()
    if Cb.error or not Cb.code:
        print("LOGIN_ERROR: %s" % (Cb.error or "no code"), flush=True)
        return 3

    used_flow = flow
    if Cb.state != state:
        try:
            with open(os.path.join(pend_dir, (Cb.state or "") + ".json"), encoding="utf-8") as f:
                pend = json.load(f)
            used_flow = build_flow(cfg, pend.get("redirect", redirect))
            used_flow.code_verifier = pend.get("verifier") or None
        except Exception as e:  # noqa: BLE001
            print("LOGIN_ERROR: unknown state (%r)" % (e,), flush=True)
            return 4
    used_flow.oauth2session.scope = None
    token = used_flow.fetch_token(code=Cb.code)
    store_credentials(keyring, used_flow, token)
    email = ""
    try:
        q = urllib.parse.urlencode({"access_token": token.get("access_token", "")})
        with urllib.request.urlopen("https://oauth2.googleapis.com/tokeninfo?" + q,
                                    timeout=15) as r:
            email = json.loads(r.read().decode()).get("email", "")
    except Exception as e:  # noqa: BLE001
        print("WARN whoami: %r" % (e,), flush=True)
    if not email:
        email = fetch_email(used_flow.credentials, args.email)
    if email:
        with open(os.path.join(a, "email.txt"), "w", encoding="utf-8") as f:
            f.write(email + "\n")
    if marker_written:
        oauth_inspect.clear_pending_marker(a)
    print("TOKEN_SAVED account=%d" % args.account, flush=True)
    print("LOGIN_OK: " + (email or "unknown"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
