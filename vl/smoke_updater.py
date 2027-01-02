# -*- coding: utf-8 -*-
"""Headless smoke test for the in-app updater + account management UI (v1.3.0).

Covers:
  1. vl.updater version comparison / release-info normalisation;
  2. check_for_update() against a MOCKED release feed (no real network) and a
     real local HTTP server: new version detected, cached for 24 h, older
     version -> no update, error path is non-fatal;
  3. auto-check switch persistence (UI settings + installer prefs precedence,
     VL_AUTO_UPDATE=0 override);
  4. download_update(): local server asset + SHA256SUMS.txt verification,
     tampered SHA rejected and the file removed, missing asset -> clear error;
  5. Install tab (withdrawn root): Updates card (switch, Check now, Download &
     install) and Manage-account row (selector, Revoke, Remove) render in
     EN/RU, and no-account state disables the buttons gracefully.

Run from the repo root:
    runtime\\python\\python.exe -m vl.smoke_updater
"""
from __future__ import annotations

import functools
import hashlib
import http.server
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

PASS, FAIL = 0, 0


def check(name: str, ok: bool, detail: str = "") -> bool:
    global PASS, FAIL
    if ok:
        PASS += 1
        print("  PASS  %s%s" % (name, (" — " + detail) if detail else ""), flush=True)
    else:
        FAIL += 1
        print("  FAIL  %s%s" % (name, (" — " + detail) if detail else ""), flush=True)
    return ok


class _Server:
    """Tiny local HTTP server serving a directory (release assets / API feed)."""

    def __init__(self, directory: str):
        self.directory = directory
        self.httpd = None
        self.port = 0

    def __enter__(self):
        directory = self.directory

        class H(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **k):
                super().__init__(*a, directory=directory, **k)

            def log_message(self, *a):
                pass

        self.httpd = socketserver.TCPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    @property
    def base(self) -> str:
        return "http://127.0.0.1:%d/" % self.port

    def __exit__(self, *exc):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:  # noqa: BLE001
            pass


def test_version_compare(upd) -> None:
    cases = [
        ("v1.3.0", "1.2.0", True),
        ("1.2.0", "1.2.0", False),
        ("1.2.1", "1.2.0", True),
        ("v1.10.0", "1.9.9", True),
        ("v1.2.0-rc1", "1.2.0", False),
        ("v1.2.0", "v1.2.0", False),
        ("v0.0.1", "1.2.0", False),
    ]
    bad = [(a, b, upd.is_newer(a, b)) for a, b, want in cases if upd.is_newer(a, b) != want]
    check("is_newer version comparison", not bad, str(bad) if bad else "%d cases" % len(cases))


def test_check_and_cache(upd) -> None:
    calls = {"n": 0}
    release = {
        "tag_name": "v9.9.9",
        "html_url": "https://example.invalid/release",
        "body": "Release notes line 1\nline 2",
        "published_at": "2027-01-01T00:00:00Z",
        "assets": [
            {"name": "VirtualLive-Setup-9.9.9.exe", "browser_download_url": "http://x/y.exe", "size": 123},
            {"name": "SHA256SUMS.txt", "browser_download_url": "http://x/sums.txt", "size": 10},
        ],
    }

    def fake_fetch(url, timeout=8.0):
        calls["n"] += 1
        return release

    info = upd.check_for_update(force=True, _fetch=fake_fetch)
    check("check_for_update detects a newer release",
          bool(info.get("ok")) and info.get("has_update") is True and info.get("latest") == "v9.9.9",
          "current=%s latest=%s" % (info.get("current"), info.get("latest")))
    check("release notes and assets parsed",
          "Release notes" in str(info.get("body")) and len(info.get("assets") or []) == 2)
    n_before = calls["n"]

    def fail_fetch(url, timeout=8.0):
        raise AssertionError("cache miss: the API should not be called again")

    info2 = upd.check_for_update(force=False, _fetch=fail_fetch)
    check("24 h cache serves the previous result without a request",
          bool(info2.get("ok")) and info2.get("cached") is True and info2.get("has_update") is True
          and calls["n"] == n_before)
    # cached_update() (used by the Updates card on startup and by the shell
    # notice) must return the SAME shape as check_for_update, including ok and
    # cached — otherwise a fresh 24 h cache rendered an empty card and logged a
    # false "could not check" (found on the installed 1.3.0 app).
    cached = upd.cached_update()
    check("cached_update() returns ok/cached/error + release fields",
          cached.get("ok") is True and cached.get("cached") is True
          and cached.get("has_update") is True and cached.get("latest") == "v9.9.9"
          and "Release notes" in str(cached.get("body")) and cached.get("error") == "",
          json.dumps({k: cached.get(k) for k in ("ok", "cached", "latest", "has_update")}))
    started = upd.auto_check_startup(force=False)
    check("auto_check_startup() with a fresh cache returns usable cached info (no network)",
          started.get("ok") is True and started.get("cached") is True and calls["n"] == n_before,
          json.dumps({k: started.get(k) for k in ("ok", "cached", "latest", "has_update")}))

    def older_fetch(url, timeout=8.0):
        return {"tag_name": "v0.0.1", "assets": []}

    info3 = upd.check_for_update(force=True, _fetch=older_fetch)
    check("older latest -> no update", info3.get("has_update") is False, "latest=%s" % info3.get("latest"))

    # error path
    def err_fetch(url, timeout=8.0):
        raise OSError("network down")

    info4 = upd.check_for_update(force=True, _fetch=err_fetch)
    check("network error is non-fatal and reported", info4.get("ok") is False and bool(info4.get("error")),
          str(info4.get("error"))[:50])
    # cached failure: cached_update() must carry ok=False + error (the UI
    # must not treat it as "update available" / an empty successful check).
    c_err = upd.cached_update()
    check("cached failure keeps ok=False and the error text",
          c_err.get("ok") is False and c_err.get("cached") is True and bool(c_err.get("error")),
          "ok=%r err=%r" % (c_err.get("ok"), str(c_err.get("error"))[:40]))


def test_toggle_and_prefs(upd, paths) -> None:
    upd.set_auto_check(False)
    check("auto-check switch off persists", upd.auto_check_enabled() is False)
    upd.set_auto_check(True)
    check("auto-check switch on persists", upd.auto_check_enabled() is True)
    # installer-written preference is used when the UI has not saved a choice
    data = upd._read_all()
    upd._write_all(data, drop=(upd.PREF_AUTO_CHECK,))
    prefs_path = upd._prefs_path()
    with open(prefs_path, "w", encoding="utf-8") as f:
        f.write('{"auto_check": false}')
    check("installer prefs honoured when the UI has no override", upd.auto_check_enabled() is False)
    upd.set_auto_check(True)
    with open(prefs_path, "w", encoding="utf-8") as f:
        f.write('{"auto_check": false}')
    check("explicit UI choice overrides installer prefs", upd.auto_check_enabled() is True)
    os.environ["VL_AUTO_UPDATE"] = "0"
    try:
        check("VL_AUTO_UPDATE=0 disables the check", upd.auto_check_enabled() is False)
    finally:
        os.environ.pop("VL_AUTO_UPDATE", None)
    upd.set_auto_check(True)


def test_download(upd) -> None:
    work = tempfile.mkdtemp(prefix="vl_upd_assets_")
    try:
        exe_name = "VirtualLive-Setup-9.9.9.exe"
        payload = os.urandom(512 * 1024)
        with open(os.path.join(work, exe_name), "wb") as f:
            f.write(payload)
        sha = hashlib.sha256(payload).hexdigest()
        with open(os.path.join(work, "SHA256SUMS.txt"), "w", encoding="utf-8") as f:
            f.write("%s  %s\n" % (sha, exe_name))
        with _Server(work) as srv:
            info = {
                "ok": True, "current": "1.2.0", "latest": "v9.9.9", "has_update": True,
                "html_url": "https://example.invalid/release", "body": "notes",
                "assets": [
                    {"name": exe_name, "url": srv.base + exe_name, "size": len(payload)},
                    {"name": "SHA256SUMS.txt", "url": srv.base + "SHA256SUMS.txt", "size": 80},
                ],
            }
            asset = upd.installer_asset(info)
            check("installer asset picked for this platform",
                  bool(asset) and asset["name"] == exe_name, str(asset and asset["name"]))
            prog: list = []
            res = upd.download_update(info, progress=lambda d, t: prog.append((d, t)),
                                      log=lambda m: None)
            check("download_update succeeds + SHA-256 verified",
                  bool(res.get("ok")) and res.get("sha256") == sha
                  and os.path.isfile(res.get("path", "")), "%.1f KB" % (len(payload) / 1024))
            check("download progress reported", len(prog) >= 1)
            # Verification phase must be signalled as (0, size): the UI can then
            # show a determinate "Verifying · N%" bar (fresh2: it used to be
            # (0, None) and the bar stayed indeterminate at ~80-90 %).
            after_dl = False
            verify_start = False
            for d, t in prog:
                if t == len(payload) and d == len(payload):
                    after_dl = True
                if after_dl and d == 0 and t == len(payload):
                    verify_start = True
                    break
            check("download signals the SHA-256 verification phase as (0, size)",
                  verify_start, "events=%s" % (prog[:6],))
            with open(os.path.join(work, "SHA256SUMS.txt"), "w", encoding="utf-8") as f:
                f.write("%s  %s\n" % ("0" * 64, exe_name))
            try:
                os.remove(res["path"])
            except OSError:
                pass
            res2 = upd.download_update(info, log=lambda m: None)
            check("tampered SHA-256 is rejected and the file removed",
                  res2.get("ok") is False and not os.path.isfile(res2.get("path") or "x")
                  and "SHA-256" in str(res2.get("error")))
            info_bad = dict(info)
            info_bad["assets"] = [{"name": exe_name, "url": srv.base + "missing.exe", "size": 10}]
            res3 = upd.download_update(info_bad, log=lambda m: None, retries=1)
            check("missing asset -> clear error", res3.get("ok") is False and bool(res3.get("error")))
            r4 = upd.apply_update(os.path.join(work, "does-not-exist.exe"))
            check("apply_update with a missing file fails cleanly", r4.get("ok") is False)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_ui() -> None:
    try:
        import customtkinter as ctk
    except Exception as exc:  # noqa: BLE001
        check("UI smoke (customtkinter available)", False, repr(exc))
        return
    from vl import i18n, install_tab

    # The tab schedules a background auto-check 700 ms after it is built.  In
    # this UI test we simulate reports ourselves, so disable the automatic check
    # (otherwise a real GitHub request could land and overwrite the simulated
    # "update available" state — flaky and network-dependent).
    old_auto = os.environ.get("VL_AUTO_UPDATE")
    os.environ["VL_AUTO_UPDATE"] = "0"

    root = ctk.CTk()
    root.withdraw()
    try:
        i18n.set_language("en", persist=False)
        tab = install_tab.InstallTab(root)
        tab.pack(fill="both", expand=True)
        for _ in range(10):
            root.update()
            time.sleep(0.04)
        check("Install tab builds with Updates + Manage-account sections",
              hasattr(tab, "upd_auto_sw") and hasattr(tab, "btn_upd_check")
              and hasattr(tab, "btn_acc_revoke") and hasattr(tab, "btn_acc_remove"))
        check("version line shows APP_VERSION", "1.2" in tab.upd_cur_lbl.cget("text") or
              tab.upd_cur_lbl.cget("text").startswith("Installed version"))
        check("no-account state disables revoke/remove",
              str(tab.btn_acc_revoke.cget("state")) == "disabled"
              and str(tab.btn_acc_remove.cget("state")) == "disabled")
        # simulate an update report -> install button enabled
        tab._on_upd_report({"info": {"ok": True, "current": "1.2.0", "latest": "v9.9.9",
                                     "has_update": True, "body": "Fixes", "assets": []},
                            "auto": False})
        root.update()
        check("update available enables Download & install",
              str(tab.btn_upd_install.cget("state")) == "normal"
              and "v9.9.9" in tab.btn_upd_install.cget("text")
              and "New version" in tab.upd_state_lbl.cget("text"))
        # up to date
        tab._on_upd_report({"info": {"ok": True, "current": "1.2.0", "latest": "v1.2.0",
                                     "has_update": False, "assets": []}, "auto": False})
        root.update()
        check("up-to-date state disables the install button",
              str(tab.btn_upd_install.cget("state")) == "disabled"
              and "latest" in tab.upd_state_lbl.cget("text").lower())
        # RU
        i18n.set_language("ru", persist=False)
        tab.retranslate()
        root.update()
        check("EN/RU switch re-renders Updates and account management",
              "Установленная версия" in tab.upd_cur_lbl.cget("text")
              and tab.btn_acc_revoke.cget("text") == "Отозвать доступ Google"
              and tab.btn_acc_remove.cget("text") == "Удалить аккаунт")
        # In-app disclaimer + reporting links (About card, v1.3.1)
        from vl import paths
        disc_ru = str(tab.about_disc_lbl.cget("text"))
        check("RU About disclaimer: no data collection + responsibility",
              "Сбор данных отсутствует" in disc_ru and "телеметрии" in disc_ru
              and "ответственности не несут" in disc_ru,
              disc_ru[:90])
        i18n.set_language("en", persist=False)
        tab.retranslate()
        root.update()
        disc_en = str(tab.about_disc_lbl.cget("text"))
        check("EN About disclaimer: no data collection + responsibility",
              "No data collection" in disc_en and "no telemetry" in disc_en
              and "solely responsible" in disc_en and "no liability" in disc_en,
              disc_en[:90])
        about_label_texts = []

        def _scan(w):
            for c in w.winfo_children():
                try:
                    t = c.cget("text")
                except Exception:  # noqa: BLE001
                    t = ""
                if isinstance(t, str):
                    about_label_texts.append(t)
                _scan(c)

        _scan(tab._about_card)
        check("About card: bug report / security / privacy / license links present",
              any("Report a bug" in t for t in about_label_texts)
              and any("Security policy" in t for t in about_label_texts)
              and any("Privacy & data" in t for t in about_label_texts)
              and any("License & notices" in t for t in about_label_texts),
              str([t for t in about_label_texts if t.startswith(("🐞", "🔐", "📄", "📜"))][:4]))
        check("About card: links point at GitHub (issues, security, privacy, notice)",
              paths.ISSUES_URL.endswith("/issues/new/choose")
              and paths.SECURITY_URL.endswith("/blob/main/SECURITY.md")
              and paths.PRIVACY_URL.endswith("/blob/main/PRIVACY.md")
              and paths.NOTICE_URL.endswith("/blob/main/NOTICE.md")
              and paths.APP_URL.startswith("https://github.com/AkitaFI/VirtualLive"))
        tab.shutdown()
    finally:
        if old_auto is None:
            os.environ.pop("VL_AUTO_UPDATE", None)
        else:
            os.environ["VL_AUTO_UPDATE"] = old_auto
        try:
            root.destroy()
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="vl_smoke_updater_")
    os.environ["VL_UI_SETTINGS"] = os.path.join(tmp, "ui_settings.json")
    os.environ["VL_CACHE_DIR"] = tmp
    os.environ["VL_ACCOUNTS_DIR"] = os.path.join(tmp, "accounts")
    os.environ["VL_LANG"] = "en"
    print("== updater / account-management smoke ==")
    print("python:", sys.executable, sys.version.split()[0])
    try:
        from vl import updater, paths
        os.makedirs(os.path.join(tmp, "accounts"), exist_ok=True)
        test_version_compare(updater)
        test_check_and_cache(updater)
        test_toggle_and_prefs(updater, paths)
        test_download(updater)
        test_ui()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n== summary: %d passed, %d failed ==" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
