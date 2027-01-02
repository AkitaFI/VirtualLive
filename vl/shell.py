# -*- coding: utf-8 -*-
"""VirtualLive — unified window (sidebar + Voice / Face swap / Install tabs).

Monochrome "iOS 26 liquid glass" shell: black canvas, near-black glass cards,
white pill navigation and a language pill (EN | РУ) in the sidebar.  English
is the default on first run; the choice is persisted in cache/ui_settings.json.
"""
from __future__ import annotations

import os
import sys
import threading
import traceback

import customtkinter as ctk

from . import i18n, paths, plat, theme, widgets

# Palette aliases (kept for backwards compatibility with older imports).
BG = theme.BG
CARD = theme.CARD
CARD2 = theme.CARD_2
BORDER = theme.BORDER
FG = theme.FG
DIM = theme.DIM
ACCENT = theme.ACCENT
ACCENT_HOVER = theme.ACCENT_HOVER
GOOD = theme.GOOD
WARN = theme.WARN
BAD = theme.BAD
VIOLET = theme.VIOLET

FONT = theme.UI_FONT

TABS = (
    ("voice", "🎙", "nav.voice", "nav.voice.sub"),
    ("faceswap", "🎭", "nav.faceswap", "nav.faceswap.sub"),
    ("install", "⬇", "nav.install", "nav.install.sub"),
)
SIDE_WIDTH = 248


def _font(size: int = 12, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT, size=size, weight=weight)


class VirtualLiveShell(ctk.CTk):
    def __init__(self) -> None:
        theme.apply_ctk_theme()
        super().__init__(fg_color=theme.BG)
        self.title("VirtualLive")
        self.geometry("1460x920")
        self.minsize(1240, 780)
        self.configure(fg_color=theme.BG)
        try:
            ico = os.path.join(paths.ASSETS_DIR, "virtuallive.ico")
            if os.path.isfile(ico):
                self.iconbitmap(default=ico)
        except Exception:  # noqa: BLE001
            pass
        self._tabs: dict[str, ctk.CTkFrame] = {}
        self._nav: dict[str, widgets.PillButton] = {}
        self._current: str | None = None
        self._closing = False
        self._lang_callback = None
        # Make sure the language is resolved once (env -> saved -> EN default).
        i18n.current_language()
        self._build()
        i18n.on_change(self._on_language_changed)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(120, lambda: self.show_tab("voice"))
        self.after(1200, self._auto_check_updates)

    # ------------------------------------------------------------ updates
    def _auto_check_updates(self) -> None:
        """Background startup update check (only when enabled and due).

        If auto-check is enabled and a fresh (< 24 h) cached result says a newer
        version exists, show the notice immediately without hitting the network
        (so a restart within the cache window still surfaces the update in the
        sidebar).  When a check is due, it runs in a worker thread.
        """
        try:
            from . import updater
            if not updater.auto_check_enabled():
                return
            if not updater.should_auto_check():
                cached = updater.cached_update() or {}
                if cached.get("ok") and cached.get("has_update"):
                    self._pending_update = cached
                    self._show_update_pill(cached)
                return
        except Exception:  # noqa: BLE001
            return

        def work() -> None:
            info: dict = {}
            try:
                from . import updater
                info = updater.auto_check_startup(force=False) or {}
            except Exception:  # noqa: BLE001
                return
            if info and info.get("ok") and info.get("has_update"):
                self._pending_update = info
                try:
                    self.after(0, lambda: self._show_update_pill(info))
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=work, name="vl-update-check", daemon=True).start()

    def _show_update_pill(self, info: dict) -> None:
        """Non-blocking notice in the sidebar: a new version is available."""
        try:
            v = info.get("latest") or "?"
            text = i18n.t("shell.update_available", version=v)
            if hasattr(self, "_ver_lbl") and self._ver_lbl.winfo_exists():
                self._ver_lbl.configure(text="v%s  ·  %s" % (paths.APP_VERSION, text))
        except Exception:  # noqa: BLE001
            pass
        try:
            self._set_status(i18n.t("shell.update_available", version=info.get("latest") or "?"),
                             WARN)
        except Exception:  # noqa: BLE001
            pass

    def _on_version_click(self) -> None:
        if self._pending_update:
            self.show_tab("install")
            return
        self.show_tab("install")
        try:
            tab = self._tabs.get("install")
            if tab is not None and hasattr(tab, "check_updates_now"):
                self.after(250, getattr(tab, "check_updates_now"))
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        side = ctk.CTkFrame(self, fg_color=theme.SIDE, corner_radius=0, width=SIDE_WIDTH,
                            border_width=0)
        side.grid(row=0, column=0, sticky="nsw")
        side.grid_propagate(False)
        side.grid_columnconfigure(0, weight=1)
        side.grid_rowconfigure(8, weight=1)
        self._side = side

        # thin glass highlight between the sidebar and the page
        sep = ctk.CTkFrame(self, fg_color=theme.BORDER, width=1, corner_radius=0)
        sep.grid(row=0, column=0, sticky="nse", padx=(SIDE_WIDTH - 1, 0))
        sep.grid_propagate(False)

        # --- logo ---
        logo = ctk.CTkFrame(side, fg_color="transparent")
        logo.grid(row=0, column=0, sticky="ew", padx=18, pady=(22, 6))
        logo.grid_columnconfigure(1, weight=1)
        png = os.path.join(paths.ASSETS_DIR, "virtuallive_256.png")
        if os.path.isfile(png):
            try:
                from PIL import Image
                logo_img = theme.mono_image(Image.open(png))
                img = ctk.CTkImage(light_image=logo_img, dark_image=logo_img,
                                   size=(42, 42))
                self._logo_img = img
                ctk.CTkLabel(logo, image=img, text="").grid(row=0, column=0, rowspan=2,
                                                             padx=(0, 10), sticky="w")
            except Exception:  # noqa: BLE001
                pass
        ctk.CTkLabel(logo, text="VirtualLive", text_color=theme.FG,
                     font=_font(20, "bold")).grid(row=0, column=1, sticky="w")
        self._tagline = ctk.CTkLabel(logo, text=i18n.t("app.tagline"), text_color=theme.DIM,
                                     font=_font(11))
        self._tagline.grid(row=1, column=1, sticky="w")

        # --- section label ---
        self._sections_lbl = ctk.CTkLabel(side, text=i18n.t("nav.sections"), text_color=theme.DIM_2,
                                          font=_font(10, "bold"), anchor="w")
        self._sections_lbl.grid(row=1, column=0, sticky="w", padx=24, pady=(20, 8))

        # --- nav pills ---
        for i, (key, icon, title_key, _sub) in enumerate(TABS, start=2):
            btn = widgets.PillButton(
                side, text="  %s   %s" % (icon, i18n.t(title_key)), anchor="w", height=46,
                corner_radius=23, border_width=0, fg_color="transparent",
                hover_color=theme.BTN_GHOST_HOVER, text_color=theme.DIM,
                font=_font(13, "bold"), command=lambda k=key: self.show_tab(k),
            )
            btn.grid(row=i, column=0, sticky="ew", padx=12, pady=3)
            self._nav[key] = btn

        # --- footer: language pill + status + version + link ---
        foot = ctk.CTkFrame(side, fg_color="transparent")
        foot.grid(row=9, column=0, sticky="sew", padx=16, pady=(0, 16))
        foot.grid_columnconfigure(0, weight=1)

        self._lang_lbl = ctk.CTkLabel(foot, text=i18n.t("nav.language"), text_color=theme.DIM_2,
                                      font=_font(10, "bold"), anchor="w")
        self._lang_lbl.grid(row=0, column=0, sticky="w", pady=(0, 5))
        self.lang_seg = widgets.GlassSegmentedButton(
            foot, values=["EN", "РУ"],
            command=self._on_lang_pill,
            **theme.seg_kwargs(height=36, corner_radius=18, font=_font(11, "bold")),
        )
        self.lang_seg.grid(row=1, column=0, sticky="ew", pady=(0, 14))
        self.lang_seg.set(i18n.LANGUAGE_LABELS.get(i18n.current_language(), "EN"))
        self._sync_lang_pill()

        # status pill: dot + status text
        status_card = ctk.CTkFrame(foot, fg_color=theme.CARD, corner_radius=18,
                                   border_width=1, border_color=theme.BORDER)
        status_card.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        status_card.grid_columnconfigure(1, weight=1)
        self.status_dot = ctk.CTkLabel(status_card, text="●", text_color=theme.GOOD,
                                       font=_font(11), anchor="w")
        self.status_dot.grid(row=0, column=0, sticky="w", padx=(12, 6), pady=8)
        self.status_text = ctk.CTkLabel(status_card, text=i18n.t("status.ready"),
                                        text_color=theme.FG_SOFT, font=_font(11, "bold"),
                                        anchor="w")
        self.status_text.grid(row=0, column=1, sticky="w", padx=(0, 12), pady=8)

        self._ver_lbl = ctk.CTkLabel(foot, text="v" + paths.APP_VERSION, text_color=theme.DIM_2,
                                     font=_font(10), anchor="w")
        self._ver_lbl.grid(row=3, column=0, sticky="w", pady=(0, 4))
        try:  # click the version to check for updates / open the Install tab
            self._ver_lbl.bind("<Button-1>", lambda _e: self._on_version_click())
            self._ver_lbl.configure(cursor="hand2")
        except Exception:  # noqa: BLE001
            pass
        self._pending_update: dict = {}
        self._github_btn = widgets.PillButton(
            foot, text=i18n.t("shell.github"), height=32, corner_radius=16,
            fg_color="transparent", hover_color=theme.BTN_GHOST_HOVER, text_color=theme.DIM,
            border_width=0, font=_font(10), anchor="w",
            command=lambda: plat.open_url(paths.APP_URL))
        self._github_btn.grid(row=4, column=0, sticky="ew")

        # --- page container ---
        self.page = ctk.CTkFrame(self, fg_color=theme.BG, corner_radius=0)
        self.page.grid(row=0, column=1, sticky="nsew")
        self.page.grid_columnconfigure(0, weight=1)
        self.page.grid_rowconfigure(0, weight=1)
        self._page = self.page

    # ------------------------------------------------------------------ language
    def _sync_lang_pill(self) -> None:
        label = i18n.LANGUAGE_LABELS.get(i18n.current_language(), "EN")
        try:
            if self.lang_seg.get() != label:
                self.lang_seg.set(label)
        except Exception:  # noqa: BLE001
            pass

    def _on_lang_pill(self, value: str) -> None:
        lang = "ru" if value == "РУ" else "en"
        if lang == i18n.current_language():
            return
        i18n.set_language(lang)
        # i18n.on_change -> _on_language_changed (retranslates everything live)

    def _on_language_changed(self, lang: str) -> None:
        if self._closing:
            return
        self._retranslate()

    def _retranslate(self) -> None:
        try:
            self._tagline.configure(text=i18n.t("app.tagline"))
            self._sections_lbl.configure(text=i18n.t("nav.sections"))
            self._lang_lbl.configure(text=i18n.t("nav.language"))
            self._github_btn.configure(text=i18n.t("shell.github"))
            for key, icon, title_key, _sub in TABS:
                btn = self._nav.get(key)
                if btn is not None:
                    try:
                        btn.configure(text="  %s   %s" % (icon, i18n.t(title_key)))
                    except Exception:  # noqa: BLE001
                        pass
            self._sync_lang_pill()
            self._style_nav()
            if self._current:
                self._set_status(i18n.t("nav." + self._current), theme.DIM)
            for key, tab in list(self._tabs.items()):
                fn = getattr(tab, "retranslate", None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:  # noqa: BLE001
                        pass
            if not self._current and self._tabs:
                self._set_status(i18n.t("status.ready"), theme.DIM)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ tabs
    def show_tab(self, key: str) -> None:
        if key == self._current:
            return
        frame = self._ensure_tab(key)
        if frame is None:
            return
        for k, f in self._tabs.items():
            if k != key:
                try:
                    f.grid_remove()
                except Exception:  # noqa: BLE001
                    pass
        try:
            # start the incoming tab slightly offset; the slide_in() animation
            # eases it to its final position (cheap, after()-based).
            frame.grid(row=0, column=0, sticky="nsew", padx=(22, 0))
        except Exception:  # noqa: BLE001
            pass
        widgets.slide_in(frame, axis="x", from_px=22, steps=7, interval=16, base_padx=0)
        self._current = key
        self._style_nav()
        self._set_status(i18n.t("nav." + key), theme.DIM)

    def _style_nav(self) -> None:
        for k, btn in self._nav.items():
            active = k == self._current
            try:
                if active:
                    btn.set_base_color(theme.PRIMARY_FILL, hover=theme.PRIMARY_HOVER)
                    btn.configure(text_color=theme.PRIMARY_TEXT, border_width=0)
                else:
                    btn.set_base_color("transparent", hover=theme.BTN_GHOST_HOVER)
                    btn.configure(text_color=theme.DIM, border_width=0)
            except Exception:  # noqa: BLE001
                pass

    def _ensure_tab(self, key: str):
        if key in self._tabs:
            return self._tabs[key]
        try:
            if key == "voice":
                frame = self._make_voice()
            elif key == "faceswap":
                frame = self._make_faceswap()
            elif key == "install":
                frame = self._make_install()
            else:
                return None
        except Exception as exc:  # noqa: BLE001
            self._show_error(key, exc)
            return None
        self._tabs[key] = frame
        return frame

    def _add_paths(self) -> None:
        for p in (paths.VOICE_DIR, paths.FACE_DIR, paths.ROOT):
            if p not in sys.path:
                sys.path.insert(0, p)

    def _make_voice(self):
        self._add_paths()
        from voice_tab import VoiceTab  # noqa: PLC0415
        frame = VoiceTab(self.page)
        self.voice_tab = frame
        return frame

    def _make_faceswap(self):
        self._add_paths()
        from fs_tab import FaceSwapTab  # noqa: PLC0415
        frame = FaceSwapTab(self.page)
        self.fs_tab = frame
        return frame

    def _make_install(self):
        from .install_tab import InstallTab  # noqa: PLC0415
        frame = InstallTab(
            self.page,
            on_add_account=self._start_add_account,
            on_voices_changed=self._voices_changed,
            switch_cb=self.show_tab,
        )
        self.install_tab = frame
        return frame

    def _start_add_account(self) -> None:
        """Open the voice tab and run its Google login flow."""
        self.show_tab("voice")
        vt = getattr(self, "voice_tab", None)
        if vt is not None and hasattr(vt, "add_account"):
            try:
                vt.add_account()
            except Exception as exc:  # noqa: BLE001
                self._set_status(i18n.t("shell.login_start_failed", exc), BAD)

    def _voices_changed(self) -> None:
        vt = getattr(self, "voice_tab", None)
        if vt is not None:
            if hasattr(vt, "refresh_voices"):
                try:
                    vt.refresh_voices()
                except Exception:  # noqa: BLE001
                    pass
        try:
            self.install_tab.refresh()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ misc
    def _set_status(self, text: str, color: str = theme.DIM) -> None:
        try:
            self.status_text.configure(text=text, text_color=theme.FG_SOFT)
            self.status_dot.configure(text_color=color)
        except Exception:  # noqa: BLE001
            pass

    def _show_error(self, key: str, exc: BaseException) -> None:
        tb = traceback.format_exc()
        try:
            os.makedirs(paths.LOGS_DIR, exist_ok=True)
            with open(os.path.join(paths.LOGS_DIR, "shell_error.log"), "a", encoding="utf-8") as f:
                f.write("\n=== tab %s failed ===\n%s\n" % (key, tb))
        except Exception:  # noqa: BLE001
            pass
        for w in self.page.winfo_children():
            try:
                w.destroy()
            except Exception:  # noqa: BLE001
                pass
        box = ctk.CTkFrame(self.page, fg_color=theme.CARD, corner_radius=theme.RADIUS_CARD,
                           border_width=1, border_color=theme.BAD)
        box.grid(row=0, column=0, sticky="nsew", padx=30, pady=30)
        box.grid_columnconfigure(0, weight=1)
        section = i18n.t("nav." + key) if key in ("voice", "faceswap", "install") else key
        ctk.CTkLabel(box, text=i18n.t("shell.tab_failed", name=section), text_color=theme.BAD,
                     font=_font(19, "bold")).grid(row=0, column=0, padx=24, pady=(24, 8))
        ctk.CTkLabel(box, text="%s: %s" % (type(exc).__name__, exc), text_color=theme.FG,
                     font=_font(12), wraplength=820, justify="left").grid(row=1, column=0,
                                                                         padx=24, pady=(0, 8))
        ctk.CTkLabel(box, text=tb[-1800:], text_color=theme.DIM,
                     font=ctk.CTkFont(family=theme.MONO_FONT, size=10), justify="left",
                     anchor="w", wraplength=820).grid(row=2, column=0, padx=24, pady=(0, 16))
        widgets.PillButton(box, text=i18n.t("shell.retry"), command=lambda: self._retry_tab(key),
                           **theme.pill_kwargs(primary=True, height=36, width=150)).grid(
            row=3, column=0, padx=24, pady=(0, 24), sticky="w")

    def _retry_tab(self, key: str) -> None:
        for w in self.page.winfo_children():
            w.destroy()
        self._tabs.pop(key, None)
        self._current = None
        self.show_tab(key)

    def _on_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            i18n.off_change(self._on_language_changed)
        except Exception:  # noqa: BLE001
            pass
        try:
            for key in ("voice", "faceswap", "install"):
                tab = self._tabs.get(key)
                if tab is not None and hasattr(tab, "shutdown"):
                    try:
                        tab.shutdown()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        try:
            self.destroy()
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="VirtualLive")
    ap.add_argument("--tab", default="voice", choices=["voice", "faceswap", "install"],
                    help="tab opened on start")
    ap.add_argument("--autostart", action="store_true", help="start the voice immediately")
    ap.add_argument("--local", action="store_true", help="voice: local GPU only")
    ap.add_argument("--cloud", action="store_true", help="voice: Colab T4 only")
    ap.add_argument("--monitor", action="store_true", help="voice: hear yourself")
    ap.add_argument("--version", action="store_true")
    args = ap.parse_args()
    if args.version:
        print("VirtualLive", paths.APP_VERSION)
        return 0
    paths.ensure_dirs()
    app = VirtualLiveShell()

    def _after_start():
        # forward voice-related CLI flags once the tab exists
        vt = getattr(app, "voice_tab", None)
        if vt is not None:
            try:
                if args.local:
                    vt._load_mode("local")
                if args.cloud:
                    vt._load_mode("cloud")
                if args.monitor:
                    vt.monitor_var.set(True)
                    vt._apply_live_settings()
                if args.autostart:
                    app.after(600, vt.start)
            except Exception:  # noqa: BLE001
                pass

    if args.tab != "voice":
        app.after(150, lambda: app.show_tab(args.tab))
        if args.tab == "install":
            app.after(250, _after_start)
    else:
        app.after(400, _after_start)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
