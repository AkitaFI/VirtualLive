# -*- coding: utf-8 -*-
"""OAuth login helper for an additional Google account (colab-cli) — Windows/macOS/Linux.

Uses the loopback redirect (http://localhost:<port>/) so the flow completes in
the user's normal browser without copy-pasting codes, stores the OAuth token in
the account's own plaintext keyring file (voice/accounts/accountN/) and writes
email.txt.

Run with an interpreter that has colab_cli + google-auth-oauthlib (the bundled
runtime python in the installed build, or the legacy voice/pycolab venv in a
dev checkout):

    runtime/python/python.exe voice/tools/login_helper.py --account 2 --port 18765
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
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

IS_WIN = os.name == "nt"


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
    """OAuth client config: colab_cli/oauth_config.json, or ~/.colab-cli-oauth-config.json."""
    pkg = _find_colab_cli()
    cands = []
    if pkg:
        cands.append(os.path.join(pkg, "oauth_config.json"))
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
    args = ap.parse_args()

    voice_dir = _root()
    if voice_dir not in sys.path:
        sys.path.insert(0, voice_dir)
    try:
        import colab_runtime as wc  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        print("LOGIN_ERROR: colab_runtime import failed: %r" % (e,), flush=True)
        return 5

    a = wc.ensure_account_dir(args.account)
    os.environ.update(wc.account_env(args.account))
    import keyring
    from google_auth_oauthlib.flow import InstalledAppFlow

    # scopes: same PUBLIC_SCOPES as colab-cli
    try:
        from colab_cli.auth import PUBLIC_SCOPES
        scopes = PUBLIC_SCOPES
    except Exception:  # noqa: BLE001
        scopes = [
            "openid",
            "https://www.googleapis.com/auth/userinfo.profile",
            "https://www.googleapis.com/auth/userinfo.email",
            "https://www.googleapis.com/auth/cloud-platform",
            "https://www.googleapis.com/auth/colaboratory",
            "https://www.googleapis.com/auth/drive.file",
        ]

    cfg = find_config()
    flow = InstalledAppFlow.from_client_config(cfg, scopes)
    redirect = "http://localhost:%d/" % args.port
    flow.redirect_uri = redirect
    kw = {"access_type": "offline", "prompt": "consent"}
    if args.email:
        kw["login_hint"] = args.email
    auth_url, state = flow.authorization_url(**kw)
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
            used_flow = InstalledAppFlow.from_client_config(cfg, scopes)
            used_flow.redirect_uri = pend.get("redirect", redirect)
            used_flow.code_verifier = pend.get("verifier") or None
        except Exception as e:  # noqa: BLE001
            print("LOGIN_ERROR: unknown state (%r)" % (e,), flush=True)
            return 4
    used_flow.oauth2session.scope = None
    token = used_flow.fetch_token(code=Cb.code)
    used_flow.oauth2session.scope = token.get("scope")
    creds = used_flow.credentials
    keyring.set_password("google-colab-cli", "oauth_token", creds.to_json())
    print("TOKEN_SAVED account=%d" % args.account, flush=True)

    email = ""
    try:
        import urllib.parse
        import urllib.request
        from google.auth.transport.requests import Request
        creds.refresh(Request())
        q = urllib.parse.urlencode({"access_token": creds.token})
        with urllib.request.urlopen("https://oauth2.googleapis.com/tokeninfo?" + q, timeout=15) as r:
            email = json.loads(r.read().decode()).get("email", "")
    except Exception as e:  # noqa: BLE001
        print("WARN whoami: %r" % (e,), flush=True)
    if not email:
        email = args.email
    if email:
        with open(os.path.join(a, "email.txt"), "w", encoding="utf-8") as f:
            f.write(email + "\n")
    print("LOGIN_OK: " + (email or "unknown"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
