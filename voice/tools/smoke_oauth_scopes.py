# -*- coding: utf-8 -*-
"""Headless smoke test for the Colab-only Google OAuth scope policy.

Run with the bundled runtime python (from the repo root):

    runtime\\python\\python.exe voice\\tools\\smoke_oauth_scopes.py

Checks (no network, no real accounts, no Tk required unless available):
  1. ``oauth_scopes.COLAB_SCOPES`` / ``requested_scopes()`` and
     ``login_helper.requested_scopes()`` are identical and request ONLY
     ``openid``, ``userinfo.email`` and ``colaboratory`` — no Drive scope
     (``drive.file`` etc.), no ``userinfo.profile``, no ``cloud-platform``;
  2. ``login_helper`` does not import ``colab_cli.auth.PUBLIC_SCOPES`` and has
     no fallback scope list, while its installed-app flow / authorization URL
     really uses the reduced list (no ``include_granted_scopes``);
  3. ``login_helper`` imports side-effect free (no Tk / keyring / ctk) and
     ``--help`` works; ``colab_cli`` config resolution works for the module /
     executable layouts;
  4. ``oauth_scopes`` helpers: normalize, drive detection (incl. unknown
     ``drive.*``), legacy detection, extras, required/missing, describe,
     is_colab_only, short_name;
  5. ``oauth_inspect`` parses a FAKE keyring token dict in a temp profile
     (plain base64 JSON like ``keyrings.alt.file.PlaintextKeyring`` writes)
     without touching the real ``voice/accounts``; also legacy ``token.json``,
     pending markers, and reconnect/legacy flags;
  6. old (Drive/profile/cloud) tokens are still treated as usable Colab tokens
     for colab-cli (``has_colab_access``) while being flagged for reconnect;
  7. ``login_helper`` scope handling: store_credentials normalizes to a LIST,
     revoke_grant treats HTTP 400 invalid_token as already-revoked;
  8. UI: ``vl/install_tab.py`` compiles; when customtkinter is importable the
     InstallTab is built in a withdrawn root, the Colab-only scope section is
     shown with real (read-only) inspection, and language switch re-renders it.

Exit code 0 = all checks passed.
"""
from __future__ import annotations

import base64
import configparser
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
VOICE_DIR = os.path.dirname(HERE)
ROOT = os.path.dirname(VOICE_DIR)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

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


def _make_fake_profile(tmp: str, scopes, *, n: int = 7, email: str = "fake@example.com") -> str:
    """Create a temp account profile with a keyring_pass.cfg token (base64 JSON)."""
    a = os.path.join(tmp, "account%d" % n)
    kdir = os.path.join(a, "AppData", "Local", "Python Keyring")
    os.makedirs(kdir, exist_ok=True)
    if email:
        with open(os.path.join(a, "email.txt"), "w", encoding="utf-8") as f:
            f.write(email + "\n")
    token = {
        "token": "ya29.fake-access-token",
        "refresh_token": "1//fake-refresh-token",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "fake-client-id.apps.googleusercontent.com",
        "client_secret": "fake-secret",
        "scopes": list(scopes),
        "universe_domain": "googleapis.com",
        "account": "",
        "expiry": "2027-01-01T00:00:00.000000Z",
    }
    raw = base64.b64encode(json.dumps(token).encode("utf-8")).decode("ascii")
    # Format like keyrings.alt.file.PlaintextKeyring: INI with wrapped base64.
    lines = [raw[i:i + 60] for i in range(0, len(raw), 60)]
    body = "[google_2Dcolab_2Dcli]\noauth_5ftoken = \n" + "".join("\t%s\n" % ln for ln in lines)
    with open(os.path.join(kdir, "keyring_pass.cfg"), "w", encoding="utf-8") as f:
        f.write(body)
    return a


def main() -> int:
    print("== OAuth scopes smoke ==")
    print("python:", sys.executable, sys.version.split()[0])
    print("root:", ROOT)

    import oauth_inspect
    import oauth_scopes
    import login_helper

    # ---- 1. requested scope list -----------------------------------------
    def t_requested_scopes():
        want = [
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
            "https://www.googleapis.com/auth/colaboratory",
        ]
        assert list(oauth_scopes.COLAB_SCOPES) == want, oauth_scopes.COLAB_SCOPES
        assert oauth_scopes.requested_scopes() == want
        assert list(login_helper.COLAB_SCOPES) == want, login_helper.COLAB_SCOPES
        assert login_helper.requested_scopes() == want
        req = oauth_scopes.requested_scopes()
        bad = [s for s in req if oauth_scopes.is_drive_scope(s)
               or s in (oauth_scopes.SCOPE_PROFILE, oauth_scopes.SCOPE_CLOUD_PLATFORM,
                        "profile", "email", "cloud-platform")]
        assert not bad, bad
        assert not hasattr(login_helper, "PUBLIC_SCOPES"), "PUBLIC_SCOPES leaked into login_helper"
        src = open(os.path.join(HERE, "login_helper.py"), encoding="utf-8").read()
        # comments may mention PUBLIC_SCOPES; active code must not import it
        active = "\n".join(ln for ln in src.splitlines()
                           if not ln.lstrip().startswith("#"))
        assert "from colab_cli.auth import" not in active, "login_helper imports colab_cli.auth"
        assert "PUBLIC_SCOPES" not in active, "login_helper references PUBLIC_SCOPES in code"
        assert "drive.file" not in active, "login_helper still mentions drive.file in code"
        return "openid, userinfo.email, colaboratory (no Drive/profile/cloud)"

    check("login_helper + oauth_scopes request exactly the reduced list", t_requested_scopes)

    # ---- 2. real flow uses only the reduced list --------------------------
    def t_flow_scope():
        from urllib.parse import parse_qs, urlparse

        cfg = {
            "installed": {
                "client_id": "fake-client-id.apps.googleusercontent.com",
                "project_id": "fake",
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
                "client_secret": "fake-secret",
                "redirect_uris": ["http://localhost"],
            }
        }
        flow = login_helper.build_flow(cfg, "http://localhost:18767/")
        assert list(flow.oauth2session.scope) == oauth_scopes.requested_scopes()
        url, state = login_helper.build_auth_url(flow, "fake@example.com")
        q = parse_qs(urlparse(url).query)
        scope = (q.get("scope") or [""])[0].split()
        assert scope == oauth_scopes.requested_scopes(), scope
        assert "drive" not in " ".join(scope).lower(), scope
        assert "include_granted_scopes" not in q, q.get("include_granted_scopes")
        assert q.get("prompt") == ["consent"], q.get("prompt")
        assert q.get("access_type") == ["offline"], q.get("access_type")
        assert q.get("login_hint") == ["fake@example.com"]
        assert q.get("redirect_uri") == ["http://localhost:18767/"]
        assert q.get("code_challenge") and q.get("code_challenge_method") == ["S256"]
        assert len(flow.code_verifier or "") >= 43
        return "scope=%s | prompt=consent offline PKCE S256" % " ".join(scope)

    check("installed-app flow / auth URL carries only reduced scopes", t_flow_scope)

    # ---- 3. import side effects + --help + config resolution -------------
    def t_import_and_help():
        # Check in a FRESH interpreter that importing login_helper pulls no Tk,
        # customtkinter, keyring or google-auth-oauthlib (the in-process modules
        # were already imported by the flow check above).
        code = (
            "import sys; sys.path.insert(0, %r); import login_helper; "
            "bad = [m for m in ('tkinter', 'customtkinter', 'keyring', "
            "'google_auth_oauthlib') if m in sys.modules]; "
            "print('BAD=' + ','.join(bad)); "
            "print('OK=' + ','.join(login_helper.requested_scopes()))"
        ) % HERE
        r0 = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            timeout=60)
        assert r0.returncode == 0, (r0.returncode, r0.stderr[-800:])
        assert "BAD=\n" in r0.stdout.replace("\r", ""), r0.stdout
        r = subprocess.run([sys.executable, os.path.join(HERE, "login_helper.py"), "--help"],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, (r.returncode, r.stderr[-500:])
        assert "--revoke-old" in r.stdout and "--force-revoke" in r.stdout, r.stdout
        cfg = login_helper.find_config()
        assert "installed" in cfg and cfg["installed"].get("client_id"), cfg
        pkg = login_helper._find_colab_cli()
        assert pkg and os.path.isdir(pkg), pkg
        assert os.path.isfile(os.path.join(pkg, "oauth_config.json")), pkg
        return "no Tk/keyring/google-auth import; --help rc=0; config=%s" % cfg["installed"].get("project_id")

    check("login_helper imports cleanly and --help works", t_import_and_help)

    # ---- 4. oauth_scopes helpers ------------------------------------------
    def t_scope_helpers():
        drive_file = "https://www.googleapis.com/auth/drive.file"
        profile = "https://www.googleapis.com/auth/userinfo.profile"
        cloud = "https://www.googleapis.com/auth/cloud-platform"
        colab = "https://www.googleapis.com/auth/colaboratory"
        email = "https://www.googleapis.com/auth/userinfo.email"
        # normalize: string, list, aliases, None, junk, dedupe
        assert oauth_scopes.normalize_scopes(None) == []
        assert oauth_scopes.normalize_scopes("") == []
        assert oauth_scopes.normalize_scopes("email openid email") == ["https://www.googleapis.com/auth/userinfo.email", "openid"]
        assert oauth_scopes.normalize_scopes([colab, "", None, colab]) == [colab]
        assert oauth_scopes.normalize_scopes("openid profile") == ["openid", profile]
        assert oauth_scopes.normalize_scopes(123) == []
        # fresh reduced set
        assert oauth_scopes.is_colab_only(oauth_scopes.COLAB_SCOPES)
        assert not oauth_scopes.has_drive_access(oauth_scopes.COLAB_SCOPES)
        assert oauth_scopes.extra_scopes(oauth_scopes.COLAB_SCOPES) == []
        assert oauth_scopes.missing_required(oauth_scopes.COLAB_SCOPES) == []
        assert oauth_scopes.legacy_scopes(oauth_scopes.COLAB_SCOPES) == []
        assert oauth_scopes.describe(oauth_scopes.COLAB_SCOPES) == ["openid", "email", "colab"]
        assert [oauth_scopes.short_name(s) for s in oauth_scopes.COLAB_SCOPES] == [
            "openid", "userinfo.email", "colaboratory"]
        # legacy token from earlier versions (drive.file + profile + cloud)
        old = ["openid", profile, email, cloud, colab, drive_file]
        assert oauth_scopes.has_drive_access(old)
        assert oauth_scopes.has_colab_access(old)          # colab-cli keeps working
        assert not oauth_scopes.is_colab_only(old)
        assert set(oauth_scopes.legacy_scopes(old)) == {drive_file, profile, cloud}
        assert set(oauth_scopes.extra_scopes(old)) == {drive_file, profile, cloud}
        assert oauth_scopes.missing_required(old) == []
        # unknown future drive.* scope is still detected as Drive
        assert oauth_scopes.is_drive_scope("https://www.googleapis.com/auth/drive.apps.readonly")
        assert oauth_scopes.has_drive_access([drive_file, "https://www.googleapis.com/auth/drive.apps.readonly"])
        assert not oauth_scopes.is_drive_scope("https://www.googleapis.com/auth/drivex")
        # missing required scope
        assert oauth_scopes.missing_required(["openid"]) == [email, colab]
        assert not oauth_scopes.has_colab_access(["openid"])
        assert not oauth_scopes.is_colab_only([])
        assert oauth_scopes.describe(old) == ["openid", "profile", "email", "cloud", "colab", "drive"]
        # Google sometimes returns short aliases in the token response
        assert oauth_scopes.normalize_scopes("email profile") == [email, profile]
        return "normalize/drive/legacy/is_colab_only/describe OK"

    check("oauth_scopes helpers", t_scope_helpers)

    # ---- 5. oauth_inspect on a fake profile (never real accounts) --------
    tmp = tempfile.mkdtemp(prefix="vl_oauth_smoke_")
    try:
        def t_fake_inspect():
            old_scopes = ["openid", "https://www.googleapis.com/auth/userinfo.profile",
                          "https://www.googleapis.com/auth/userinfo.email",
                          "https://www.googleapis.com/auth/cloud-platform",
                          "https://www.googleapis.com/auth/colaboratory",
                          "https://www.googleapis.com/auth/drive.file"]
            acc_old = _make_fake_profile(tmp, old_scopes, n=7, email="old@example.com")
            acc_new = _make_fake_profile(tmp, oauth_scopes.COLAB_SCOPES, n=8, email="new@example.com")
            info = oauth_inspect.read_token_info(acc_old)
            assert info and info["token"].get("scopes") == old_scopes, info
            assert info["source"].endswith("keyring_pass.cfg"), info["source"]
            assert oauth_inspect.read_email(acc_old) == "old@example.com"
            rep = oauth_inspect.inspect_account(7, account_dir=acc_old)
            assert rep["n"] == 7 and rep["has_token"] and rep["known"], rep
            assert rep["drive"] is True and rep["needs_reconnect"] is True, rep
            assert rep["colab_only"] is False and rep["pending"] is False, rep
            assert set(rep["tokens"]) == {"openid", "profile", "email", "cloud", "colab", "drive"}
            rep_new = oauth_inspect.inspect_account(8, account_dir=acc_new)
            assert rep_new["colab_only"] is True and rep_new["has_token"], rep_new
            assert rep_new["needs_reconnect"] is False, rep_new
            assert rep_new["drive"] is False and rep_new["extra"] == [] and rep_new["missing"] == []
            # legacy plaintext token.json fallback
            acc_leg = os.path.join(tmp, "account9")
            os.makedirs(os.path.join(acc_leg, ".config", "colab-cli"), exist_ok=True)
            with open(os.path.join(acc_leg, ".config", "colab-cli", "token.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"token": "t", "refresh_token": "r",
                           "scopes": ["openid", "https://www.googleapis.com/auth/drive.file"]}, f)
            rep_leg = oauth_inspect.inspect_account(9, account_dir=acc_leg)
            assert rep_leg["has_token"] and rep_leg["drive"] and rep_leg["needs_reconnect"], rep_leg
            assert rep_leg["colab_only"] is False and rep_leg["missing"], rep_leg
            # pending marker (old grant revoked, sign-in unfinished)
            acc_p = os.path.join(tmp, "account10")
            os.makedirs(acc_p, exist_ok=True)
            oauth_inspect.write_pending_marker(acc_p, email="pend@example.com", n=10)
            assert oauth_inspect.read_pending_marker(acc_p)["reason"] == "colab_only_reconnect"
            rep_p = oauth_inspect.inspect_account(10, account_dir=acc_p)
            assert rep_p["pending"] is True and rep_p["needs_reconnect"] is True, rep_p
            assert rep_p["email"] == "pend@example.com", rep_p
            oauth_inspect.clear_pending_marker(acc_p)
            assert oauth_inspect.read_pending_marker(acc_p) is None
            # inspect_accounts over a temp root: accounts 7/8/9 present; 10 pending marker
            # alone must still be listed so the UI can offer a retry
            oauth_inspect.write_pending_marker(acc_p, email="pend@example.com", n=10)
            reps = oauth_inspect.inspect_accounts(
                items=[{"n": 7, "email": "old@example.com"},
                       {"n": 8, "email": "new@example.com"},
                       {"n": 9, "email": ""}], roots=[tmp])
            by_n = {r["n"]: r for r in reps}
            assert {7, 8, 9, 10} <= set(by_n), sorted(by_n)
            assert by_n[7]["needs_reconnect"] and by_n[8]["colab_only"], by_n
            assert by_n[9]["needs_reconnect"] and by_n[10]["pending"], by_n
            assert oauth_inspect.needs_reconnect(reps) and {7, 9, 10} <= {
                r["n"] for r in oauth_inspect.needs_reconnect(reps)}
            return "fake keyring token, legacy token.json, pending marker all parsed"

        check("oauth_inspect parses fake keyring/legacy tokens + pending markers", t_fake_inspect)

        # ---- 6. old token still usable for colab-cli ----------------------
        def t_old_token_still_usable():
            acc_old = os.path.join(tmp, "account7")
            info = oauth_inspect.read_token_info(acc_old)
            assert info and info["token"].get("refresh_token"), info
            tok = info["token"]
            # what colab-cli's Credentials.from_authorized_user_info needs
            assert {"refresh_token", "client_id", "client_secret"} <= set(tok), list(tok)
            # and what our policy says: usable for Colab, flagged for reconnect
            assert oauth_scopes.has_colab_access(tok["scopes"])
            assert oauth_scopes.has_drive_access(tok["scopes"])
            return "legacy token loads (refresh_token/client_id/client_secret) and keeps Colab access"

        check("old token remains usable while flagged for reconnect", t_old_token_still_usable)

        # ---- 7. login_helper scope storage + revoke handling --------------
        def t_store_and_revoke():
            class FakeCreds:
                def __init__(self, scopes):
                    self.scopes = scopes

                def to_json(self):
                    return json.dumps({"scopes": self.scopes, "token": "tok",
                                       "refresh_token": "ref"})

            class FakeSession:
                def __init__(self):
                    self.scope = None

            class FakeFlow:
                def __init__(self):
                    self.oauth2session = FakeSession()

                @property
                def credentials(self):
                    return FakeCreds(self.oauth2session.scope)

            class FakeKeyring:
                def __init__(self):
                    self.saved = {}

                def set_password(self, s, u, v):
                    self.saved[(s, u)] = v

            kr = FakeKeyring()
            f = FakeFlow()
            login_helper.store_credentials(kr, f, {"scope": " ".join(oauth_scopes.COLAB_SCOPES)})
            assert isinstance(f.oauth2session.scope, list), type(f.oauth2session.scope)
            assert f.oauth2session.scope == oauth_scopes.COLAB_SCOPES
            stored = json.loads(kr.saved[("google-colab-cli", "oauth_token")])
            assert stored["scopes"] == oauth_scopes.COLAB_SCOPES, stored
            assert not any("drive" in s for s in stored["scopes"])
            # token response without scope -> fall back to the requested list
            f2 = FakeFlow()
            login_helper.store_credentials(FakeKeyring(), f2, {})
            assert f2.oauth2session.scope == oauth_scopes.COLAB_SCOPES
            # granted short aliases are normalized
            f3 = FakeFlow()
            login_helper.store_credentials(FakeKeyring(), f3, {"scope": "openid email"})
            assert f3.oauth2session.scope == [
                "openid", "https://www.googleapis.com/auth/userinfo.email"]
            # revoke_grant: invalid_token == already revoked; other HTTP error -> False
            import io
            import urllib.error

            class FakeResp:
                status = 200

                def read(self, n=-1):
                    return b""

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            orig = login_helper.urllib.request.urlopen

            def fake_ok(req, timeout=None):
                return FakeResp()

            def fake_invalid(req, timeout=None):
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", {},
                    io.BytesIO(b'{"error":"invalid_token"}'))

            def fake_err(req, timeout=None):
                raise urllib.error.HTTPError(
                    req.full_url, 500, "Server Error", {},
                    io.BytesIO(b'{"error":"server_error"}'))

            try:
                login_helper.urllib.request.urlopen = fake_ok
                ok, _ = login_helper.revoke_grant("tok")
                assert ok is True
                assert login_helper.revoke_grant("")[0] is True
                login_helper.urllib.request.urlopen = fake_invalid
                ok, detail = login_helper.revoke_grant("tok")
                assert ok is True and "invalid_token" in detail, detail
                login_helper.urllib.request.urlopen = fake_err
                ok, detail = login_helper.revoke_grant("tok")
                assert ok is False and "500" in detail, detail
            finally:
                login_helper.urllib.request.urlopen = orig
            # launch command for the UI reconnect action
            cmd = oauth_inspect.login_command("python.exe", 7, 18772, revoke_old=True)
            assert "--revoke-old" in cmd and "--account" in cmd, cmd
            assert cmd[cmd.index("--account") + 1] == "7" and cmd[cmd.index("--port") + 1] == "18772"
            assert not any("PUBLIC_SCOPES" in a for a in cmd)
            return "scope stored as list; revoke ok/invalid_token/error handled; command ok"

        check("store_credentials + revoke_grant + reconnect command", t_store_and_revoke)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ---- 8. UI import + withdrawn-root smoke (if customtkinter present) ---
    def t_ui_import():
        import py_compile
        path = os.path.join(ROOT, "vl", "install_tab.py")
        py_compile.compile(path, doraise=True)
        src = open(path, encoding="utf-8").read()
        assert "oauth_scopes" in src and "oauth_inspect" in src and "_oauth_modules" in src
        assert "Reconnect Google (Colab only)" in src or "Переподключить Google (только Colab)" in src
        import importlib.util
        if importlib.util.find_spec("customtkinter") is None:
            return "py_compile OK; customtkinter unavailable -> UI smoke skipped"
        # Own temp dir for settings (tempfile.gettempdir() may fall back to the
        # repo directory under restricted-write environments).
        ui_tmp = tempfile.mkdtemp(prefix="vl_oauth_ui_")
        os.environ["VL_UI_SETTINGS"] = os.path.join(ui_tmp, "ui_settings.json")
        import customtkinter as ctk
        from vl import i18n
        from vl.install_tab import InstallTab
        i18n._reset_for_tests("en")
        root = ctk.CTk()
        root.withdraw()
        tab = None
        try:
            tab = InstallTab(root, on_add_account=lambda: None,
                             on_voices_changed=lambda: None, switch_cb=lambda k: None)
            tab.pack(fill="both", expand=True)
            t0 = time.monotonic()
            while time.monotonic() - t0 < 15 and not (tab._oauth_ready and tab._last_report):
                root.update()
                time.sleep(0.05)
            assert tab._oauth_ready, "OAuth inspection did not finish"
            assert tab._oauth_accounts, "expected read-only inspection of real profiles (or none)"
            req = tab.oauth_req_lbl.cget("text")
            assert "openid" in req and "colaboratory" in req and "no Google Drive" in req, req
            granted = tab.oauth_granted_lbl.cget("text")
            warn = tab.oauth_warn_lbl.cget("text")
            assert granted and "Granted" in granted, granted
            assert warn, "expected a warning for legacy scopes on existing accounts"
            assert "Reconnect Google (Colab only)" in tab.btn_reconnect_oauth.cget("text")
            assert "reconnect" in tab.oauth_note_lbl.cget("text").lower(), \
                tab.oauth_note_lbl.cget("text")
            # language switch re-renders the section with i18n.tr (RU)
            i18n.set_language("ru")
            tab.retranslate()
            for _ in range(8):
                root.update()
                time.sleep(0.05)
            ru_req = tab.oauth_req_lbl.cget("text")
            assert "Запрашиваем" in ru_req, ru_req
            assert "Переподключить Google (только Colab)" in tab.btn_reconnect_oauth.cget("text")
            assert "Выдано" in tab.oauth_granted_lbl.cget("text"), tab.oauth_granted_lbl.cget("text")
            i18n.set_language("en")
            tab.retranslate()
            for _ in range(8):
                root.update()
                time.sleep(0.05)
            assert "Requested from Google" in tab.oauth_req_lbl.cget("text")
            return "InstallTab built, scopes shown, warning flagged, EN/RU switch OK"
        finally:
            if tab is not None:
                try:
                    tab.shutdown()
                except Exception:  # noqa: BLE001
                    pass
            try:
                root.destroy()
            except Exception:  # noqa: BLE001
                pass
            shutil.rmtree(ui_tmp, ignore_errors=True)

    os.environ["PYTHONIOENCODING"] = "utf-8"
    check("UI: install_tab import + Google permissions section (withdrawn root)", t_ui_import)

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
