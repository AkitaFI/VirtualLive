# -*- coding: utf-8 -*-
"""Smoke test: VirtualLive install tab + shell imports (headless-friendly)."""
from __future__ import annotations

import os
import sys
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

OUT = os.environ.get("VL_SMOKE_LOG", os.path.join(ROOT, "logs", "smoke_shell.log"))


def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(OUT), exist_ok=True)
        with open(OUT, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    try:
        import customtkinter as ctk
        from vl import catalog, drivers, installer, paths, plat
        from vl.install_tab import InstallTab
    except Exception:
        log("IMPORT FAIL\n" + traceback.format_exc())
        return 1

    log("paths: root=%s voices=%s" % (paths.ROOT, paths.VOICES_DIR))
    log("catalog voices=%s" % [v.get("id") for v in catalog.voice_catalog()])
    st = drivers.virtual_cable_state()
    log("cable state: %s" % st)
    rep = installer.environment_report()
    log("env: runtime=%s base=%s fs=%s voices=%s accounts=%s all_ready=%s" % (
        rep.get("runtime"), rep.get("base_models", {}).get("installed"),
        rep.get("fs_models", {}).get("installed"), rep.get("voices", {}).get("count"),
        rep.get("accounts", {}).get("count"), rep.get("all_ready")))

    # downloads unit checks (no network)
    from vl import downloads
    import tempfile
    tmp = tempfile.mkdtemp(prefix="vl_smoke_")
    zpath = os.path.join(tmp, "t.zip")
    import zipfile
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("a/b.txt", "hello")
        zf.writestr("../evil.txt", "bad")
    ok = False
    try:
        downloads.safe_extract_zip(zpath, os.path.join(tmp, "out"))
    except downloads.DownloadError as exc:
        ok = "небезопасный" in str(exc).lower() or "path" in str(exc).lower() or "путь" in str(exc).lower()
    log("safe_extract blocks traversal: %s" % ok)

    try:
        ctk.set_appearance_mode("dark")
        root = ctk.CTk()
        root.title("VirtualLive smoke")
        root.geometry("1300x860")
        root.withdraw()
        tab = InstallTab(root, on_add_account=lambda: log("on_add_account called"),
                         on_voices_changed=lambda: log("on_voices_changed called"),
                         switch_cb=lambda k: log("switch " + k))
        tab.pack(fill="both", expand=True)
        root.update()
        for _ in range(25):
            root.update()
            time.sleep(0.1)
        log("tab summary: %s" % tab.summary_lbl.cget("text"))
        log("tab status: %s" % tab.status_lbl.cget("text"))
        log("accounts label: %s" % tab.accounts_lbl.cget("text")[:120])
        log("voices label: %s" % tab.voices_lbl.cget("text")[:120])
        # instantiate the shell class without showing it
        from vl.shell import VirtualLiveShell
        log("shell class import ok: %s" % VirtualLiveShell.__name__)
        tab.shutdown()
        root.destroy()
        log("INSTALL_TAB_SMOKE_OK")
        return 0
    except Exception:
        log("GUI FAIL\n" + traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
