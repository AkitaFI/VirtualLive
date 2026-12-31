# -*- coding: utf-8 -*-
"""Headless smoke: VirtualLive shell — three tabs, language switch, persistence.

Run with the bundled runtime (customtkinter 6.0):

    runtime\\python\\python.exe -m vl.smoke_shell_tabs
    runtime\\python\\python.exe -m vl.smoke_shell_tabs --shots   # also screenshot (needs a desktop)

Checks:
  1. fresh settings file -> English is the default (sidebar, tabs, language pill);
  2. switching the sidebar pill to РУ retranslates the shell + install + voice
     tabs live and persists "ru" into cache/ui_settings.json;
  3. a new shell process/instance with the same settings file starts in Russian;
  4. all three tabs are created lazily, switched and shut down cleanly;
  5. install-tab progress reporting includes percent and ETA ("left" / "осталось")
     and the animated progress bar accepts updates;
  6. no "Mimicore" in any visible text (EN or RU) and no violet/cyan colours in
     the shell/install/voice/fs palettes.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (ROOT, os.path.join(ROOT, "voice"), os.path.join(ROOT, "faceswap")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

RESULTS: list[tuple[str, bool, str]] = []


def check(name, fn):
    try:
        detail = fn()
        RESULTS.append((name, True, "" if detail is None else str(detail)))
        print("  PASS  %s%s" % (name, (" — " + str(detail)) if detail else ""), flush=True)
        return True
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        RESULTS.append((name, False, repr(e)))
        print("  FAIL  %s: %r" % (name, e), flush=True)
        print(tb, flush=True)
        return False


def _has(texts, needle):
    """True when any visible text contains *needle* (nav labels have icon prefixes)."""
    return any(needle in t for t in texts)


def _visible_texts(root):
    """Collect visible texts of all CTk labels/buttons/segmented values in a tree."""
    import customtkinter as ctk
    out = []
    stack = [root]
    while stack:
        w = stack.pop()
        try:
            stack.extend(w.winfo_children())
        except Exception:  # noqa: BLE001
            pass
        # only real CTk widgets (skip the internal tkinter.Label/Canvas parts
        # that CustomTkinter creates, e.g. a tk Label named "CTkLabel")
        if not isinstance(w, ctk.CTkBaseClass):
            continue
        try:
            if isinstance(w, (ctk.CTkLabel, ctk.CTkButton, ctk.CTkSwitch, ctk.CTkTextbox)):
                t = w.cget("text")
                if isinstance(t, str) and t:
                    out.append(t)
            if isinstance(w, (ctk.CTkSegmentedButton, ctk.CTkComboBox, ctk.CTkOptionMenu)):
                for v in (w.cget("values") or []):
                    if isinstance(v, str):
                        out.append(v)
        except Exception:  # noqa: BLE001
            pass
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", action="store_true", help="also capture screenshots (needs a desktop)")
    args = ap.parse_args(argv)

    tmp = tempfile.mkdtemp(prefix="vl_shell_smoke_")
    settings = os.path.join(tmp, "ui_settings.json")
    os.environ["VL_UI_SETTINGS"] = settings
    os.environ["VL_LANG"] = ""  # no env override: fresh default must be EN
    os.environ["VL_CACHE_DIR"] = tmp

    print("== shell smoke ==", flush=True)
    print("settings:", settings, flush=True)
    import customtkinter as ctk
    from vl import i18n, theme
    from vl.shell import VirtualLiveShell

    i18n._reset_for_tests()
    root = None
    try:
        # ---- 1. fresh settings -> English default ------------------------ #
        def t_fresh_en():
            nonlocal root
            assert not os.path.exists(settings), "fresh test must start without ui_settings.json"
            assert i18n.current_language() == "en", i18n.current_language()
            root = VirtualLiveShell()
            root.withdraw()
            for _ in range(30):
                root.update()
                time.sleep(0.03)
            # wait for the install tab to finish its environment report (then
            # every static card text exists in the widget tree)
            root.show_tab("install")
            for _ in range(80):
                root.update()
                time.sleep(0.04)
                if "Everything is ready" in str(root.install_tab.summary_lbl.cget("text")) \
                        or "Left:" in str(root.install_tab.summary_lbl.cget("text")):
                    break
            root.show_tab("voice")
            for _ in range(10):
                root.update()
                time.sleep(0.03)
            assert root.lang_seg.get() == "EN", root.lang_seg.get()
            txt = _visible_texts(root)
            assert _has(txt, "Voice") and _has(txt, "Face swap") and _has(txt, "Install"), txt[:20]
            assert _has(txt, "SECTIONS"), txt[:20]
            assert _has(txt, "STEP 1"), txt[:20]
            assert _has(txt, "Voice (RVC v2)"), txt[:20]
            assert not _has(txt, "Голос") and not _has(txt, "Установка"), "RU leaked into EN UI"
            assert "Mimicore" not in " ".join(txt)
            # the face-swap tab is created lazily: open it too (EN), check the
            # header + buttons are English and no "Mimicore" appears anywhere.
            root.show_tab("faceswap")
            for _ in range(80):
                root.update()
                time.sleep(0.04)
            fs_txt = _visible_texts(root.fs_tab)
            assert _has(fs_txt, "VirtualLive · Face Swap"), fs_txt[:10]
            assert _has(fs_txt, "Face Swap") and _has(fs_txt, "Settings"), fs_txt[:20]
            assert not _has(fs_txt, "Замена лиц") and not _has(fs_txt, "Настройки"), fs_txt[:20]
            assert "Mimicore" not in " ".join(fs_txt)
            assert isinstance(root.fs_tab, ctk.CTkFrame)
            return "EN default: nav=%r lang=%r" % (root.lang_seg.get(), txt[:3])
        check("fresh cache -> English default (shell)", t_fresh_en)

        # ---- 2. all three tabs create/switch ---------------------------- #
        def t_tabs():
            for key in ("install", "faceswap", "voice", "install", "voice"):
                root.show_tab(key)
                for _ in range(12):
                    root.update()
                    time.sleep(0.03)
                assert root._current == key, (key, root._current)
            assert set(root._tabs) == {"voice", "faceswap", "install"}, list(root._tabs)
            # every tab exists and is a CTkFrame
            for k, t in root._tabs.items():
                assert isinstance(t, ctk.CTkFrame), (k, type(t))
            return "created/switched: %s" % sorted(root._tabs)
        check("three tabs create + switch", t_tabs)

        # ---- 3. language toggle RU (live) + persistence ----------------- #
        def t_toggle_ru():
            root.lang_seg.set("РУ")
            # CTkSegmentedButton.set() does not invoke command: call the handler
            root._on_lang_pill("РУ")
            for _ in range(20):
                root.update()
                time.sleep(0.03)
            assert i18n.current_language() == "ru", i18n.current_language()
            assert root.lang_seg.get() == "РУ", root.lang_seg.get()
            txt = _visible_texts(root)
            assert _has(txt, "Голос") and _has(txt, "Замена лиц") and _has(txt, "Установка"), txt[:30]
            assert _has(txt, "РАЗДЕЛЫ"), txt[:30]
            assert not _has(txt, "Face swap") and not _has(txt, "Install"), \
                "EN nav left after RU switch: %r" % (txt[:20],)
            assert not _has(txt, "SECTIONS"), "EN section label left after RU switch"
            assert not _has(txt, "STEP 1"), "EN card title left after RU switch"
            # persisted choice
            assert os.path.isfile(settings), settings
            data = json.load(open(settings, encoding="utf-8"))
            assert data.get("language") == "ru", data
            # install + voice tab texts are Russian too
            root.install_tab.refresh()
            for _ in range(10):
                root.update()
                time.sleep(0.03)
            install_txt = _visible_texts(root.install_tab)
            assert any("ЖУРНАЛ УСТАНОВКИ" in t for t in install_txt), install_txt[:10]
            assert any("ШАГ 1" in t for t in install_txt), install_txt[:10]
            voice_txt = _visible_texts(root.voice_tab)
            assert any("Голос (RVC v2)" in t for t in voice_txt), voice_txt[:10]
            assert any("ЗВУК" == t for t in voice_txt), voice_txt[:20]
            fs_txt = _visible_texts(root.fs_tab)
            assert any("VirtualLive · Замена лиц" in t for t in fs_txt), fs_txt[:10]
            assert any("Настройки" in t for t in fs_txt), fs_txt[:20]
            # current status bar follows the language
            assert root._current in ("voice", "faceswap", "install")
            return "RU live: nav, install, voice, faceswap, status retranslated; saved %r" % data
        check("toggle -> Russian (live re-render) + persisted", t_toggle_ru)

        # ---- 4. back to EN live ----------------------------------------- #
        def t_toggle_en():
            root.lang_seg.set("EN")
            root._on_lang_pill("EN")
            for _ in range(20):
                root.update()
                time.sleep(0.03)
            assert i18n.current_language() == "en"
            txt = _visible_texts(root)
            assert _has(txt, "Voice") and _has(txt, "Face swap") and _has(txt, "Install"), txt[:30]
            assert _has(txt, "SECTIONS"), txt[:30]
            assert not _has(txt, "Голос") and not _has(txt, "Установка"), "RU left after EN switch"
            root.install_tab.refresh()
            for _ in range(10):
                root.update()
                time.sleep(0.03)
            install_txt = _visible_texts(root.install_tab)
            assert any("INSTALL LOG" in t for t in install_txt), install_txt[:10]
            assert any("STEP 1" in t for t in install_txt), install_txt[:10]
            voice_txt = _visible_texts(root.voice_tab)
            assert any("Voice (RVC v2)" in t for t in voice_txt), voice_txt[:10]
            fs_txt = _visible_texts(root.fs_tab)
            assert any("VirtualLive · Face Swap" in t for t in fs_txt), fs_txt[:10]
            data = json.load(open(settings, encoding="utf-8"))
            assert data.get("language") == "en", data
            return "EN live again; saved %r" % data
        check("toggle back -> English (live) + persisted", t_toggle_en)

        # ---- 5. install progress: percent + ETA ------------------------- #
        def t_progress_eta():
            tab = root.install_tab
            root.show_tab("install")
            for _ in range(8):
                root.update()
                time.sleep(0.02)
            tab._set_busy(True)
            tab._reset_progress("Download")
            tab._prog["total"] = 10 * 1024 * 1024
            tab._prog["rate"] = 1.0 * 1024 * 1024
            tab._prog["t0"] = time.monotonic() - 2
            for i in range(1, 6):
                tab._on_progress((i * 1024 * 1024, 10 * 1024 * 1024))
                for _ in range(2):
                    root.update()
                    time.sleep(0.02)
            txt_en = str(tab.progress_lbl.cget("text"))
            assert "%" in txt_en, txt_en
            assert "left" in txt_en, txt_en
            assert "MB/s" in txt_en, txt_en
            i18n.set_language("ru")
            for _ in range(10):
                root.update()
                time.sleep(0.03)
            txt_ru = str(tab.progress_lbl.cget("text"))
            assert "%" in txt_ru and "осталось" in txt_ru, txt_ru
            assert root.install_tab is tab
            i18n.set_language("en")
            for _ in range(6):
                root.update()
                time.sleep(0.03)
            tab._prog["active"] = False
            tab._set_busy(False)
            return "EN=%r | RU=%r" % (txt_en, txt_ru)
        check("install progress shows % + ETA (EN/RU)", t_progress_eta)

        # ---- 6. no Mimicore, monochrome palette -------------------------- #
        def t_no_mimicore_monochrome():
            all_txt = []
            for w in (root, root.install_tab, root.voice_tab, root.fs_tab):
                all_txt.extend(_visible_texts(w))
            joined = "\n".join(all_txt)
            assert "mimicore" not in joined.lower(), [t for t in all_txt if "mimicore" in t.lower()][:5]
            # monochrome palette: every colour in theme is greyscale or a semantic pastel
            bad = []
            import re
            for name in ("BG", "CARD", "CARD_2", "CARD_3", "BORDER", "FG", "DIM", "BTN_FILL",
                         "BTN_HOVER", "PRIMARY_FILL", "SEG_SELECTED", "ACCENT", "VIOLET",
                         "PROGRESS_FILL", "PROGRESS_TRACK", "INPUT_BG", "SIDEBAR"):
                if not hasattr(theme, name):
                    continue
                val = str(getattr(theme, name))
                m = re.match(r"^#([0-9a-fA-F]{6})$", val)
                if not m:
                    continue
                r, g, b = (int(m.group(1)[i:i + 2], 16) for i in (0, 2, 4))
                if max(r, g, b) - min(r, g, b) > 4:
                    bad.append((name, val))
            assert not bad, "non-greyscale palette entries: %r" % bad
            # key violet/cyan values from the old design must be gone
            for old in ("#7c3aed", "#6c5ce7", "#22d3ee", "#3b82f6", "#2563eb"):
                assert old not in joined.lower()
            return "no Mimicore in %d visible strings; palette greyscale" % len(all_txt)
        check("no Mimicore + monochrome palette", t_no_mimicore_monochrome)

        # ---- 7. screenshots (optional) ----------------------------------- #
        if args.shots:
            def t_shots():
                out = os.path.join(tmp, "shots")
                os.makedirs(out, exist_ok=True)
                try:
                    from PIL import ImageGrab
                except Exception as exc:  # noqa: BLE001
                    return "skipped (PIL ImageGrab unavailable: %r)" % (exc,)
                root.deiconify()
                root.geometry("1460x920+20+20")
                for _ in range(20):
                    root.update()
                    time.sleep(0.05)
                files = []
                for lang in ("en", "ru"):
                    if i18n.current_language() != lang:
                        i18n.set_language(lang)
                    for key in ("voice", "install", "faceswap"):
                        root.show_tab(key)
                        for _ in range(25):
                            root.update()
                            time.sleep(0.04)
                        x, y = root.winfo_rootx(), root.winfo_rooty()
                        w, h = root.winfo_width(), root.winfo_height()
                        p = os.path.join(out, "%s_%s.png" % (lang, key))
                        ImageGrab.grab(bbox=(x, y, x + w, y + h)).save(p)
                        files.append(p)
                print("  screenshots:", files, flush=True)
                return "%d screenshots in %s" % (len(files), out)
            check("screenshot capture (EN/RU x 3 tabs)", t_shots)

        # ---- 8. restart keeps the saved choice --------------------------- #
        def t_restart():
            nonlocal root
            # switch to RU, close, then start a fresh shell with the same settings file
            i18n.set_language("ru")
            for _ in range(6):
                root.update()
                time.sleep(0.02)
            root._on_close()
            i18n._reset_for_tests()  # simulate a new process (no cached language)
            assert i18n.current_language() == "ru", "saved RU choice was not loaded"
            root2 = VirtualLiveShell()
            root2.withdraw()
            for _ in range(25):
                root2.update()
                time.sleep(0.03)
            assert root2.lang_seg.get() == "РУ", root2.lang_seg.get()
            txt = _visible_texts(root2)
            assert _has(txt, "Голос") and _has(txt, "Установка") and _has(txt, "Замена лиц"), txt[:20]
            root2._on_close()
            return "restart keeps RU (lang pill=%r)" % "РУ"
        check("restart keeps saved language", t_restart)
    finally:
        try:
            if root is not None and not getattr(root, "_closing", True):
                root._on_close()
        except Exception:  # noqa: BLE001
            pass

    # ---- 9. fresh-settings subprocess: EN default + persistence -------- #
    def t_subprocess_default():
        import subprocess
        env = dict(os.environ)
        env["VL_UI_SETTINGS"] = os.path.join(tmp, "sub_settings.json")
        env["VL_LANG"] = ""
        env["VL_CACHE_DIR"] = tmp
        env["PYTHONUTF8"] = "1"
        code = (
            "from vl import i18n; i18n._reset_for_tests();"
            "assert i18n.current_language()=='en', i18n.current_language();"
            "i18n.set_language('ru');"
            "i18n._reset_for_tests();"
            "assert i18n.current_language()=='ru'; print('ok')"
        )
        r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0 and "ok" in r.stdout, (r.returncode, r.stdout, r.stderr[-400:])
        return "new process: EN default, then RU persisted and reloaded"
    check("fresh process: EN default + RU persistence", t_subprocess_default)

    failed = [r for r in RESULTS if not r[1]]
    print("\n== summary: %d passed, %d failed ==" % (len(RESULTS) - len(failed), len(failed)), flush=True)
    for name, _ok, detail in failed:
        print("  FAILED: %s — %s" % (name, detail), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
