# -*- coding: utf-8 -*-
"""VirtualLive — единое окно (сайдбар + вкладки «Голос», «Замена лиц», «Установка»)."""
from __future__ import annotations

import os
import sys
import traceback

import customtkinter as ctk

from . import paths, plat

BG = "#0f1115"
CARD = "#171a21"
CARD2 = "#1e222b"
BORDER = "#2a2f3a"
FG = "#e9edf3"
DIM = "#9aa3b2"
ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"
GOOD = "#22c55e"
WARN = "#f59e0b"
BAD = "#ef4444"
VIOLET = "#7c3aed"

FONT = "Segoe UI"

TABS = (
    ("voice", "🎙", "Голос", "Замена голоса в реальном времени"),
    ("faceswap", "🎭", "Замена лиц", "Фото, видео и веб-камера"),
    ("install", "⬇", "Установка", "Драйверы, модели, голоса, вход в Colab"),
)


def _font(size: int = 12, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT, size=size, weight=weight)


class VirtualLiveShell(ctk.CTk):
    def __init__(self) -> None:
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        super().__init__(fg_color=BG)
        self.title("VirtualLive")
        self.geometry("1460x920")
        self.minsize(1240, 780)
        self.configure(fg_color=BG)
        try:
            ico = os.path.join(paths.ASSETS_DIR, "virtuallive.ico")
            if os.path.isfile(ico):
                self.iconbitmap(default=ico)
        except Exception:  # noqa: BLE001
            pass
        self._tabs: dict[str, ctk.CTkFrame] = {}
        self._nav: dict[str, ctk.CTkButton] = {}
        self._current: str | None = None
        self._closing = False
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(120, lambda: self.show_tab("voice"))

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        side = ctk.CTkFrame(self, fg_color=CARD, corner_radius=0, width=230,
                            border_width=0)
        side.grid(row=0, column=0, sticky="nsw")
        side.grid_propagate(False)
        side.grid_rowconfigure(10, weight=1)
        self._side = side

        # logo
        logo = ctk.CTkFrame(side, fg_color="transparent")
        logo.grid(row=0, column=0, sticky="ew", padx=16, pady=(20, 6))
        logo.grid_columnconfigure(1, weight=1)
        png = os.path.join(paths.ASSETS_DIR, "virtuallive_256.png")
        if os.path.isfile(png):
            try:
                from PIL import Image
                img = ctk.CTkImage(light_image=Image.open(png), dark_image=Image.open(png),
                                   size=(38, 38))
                self._logo_img = img
                ctk.CTkLabel(logo, image=img, text="").grid(row=0, column=0, rowspan=2,
                                                             padx=(0, 9), sticky="w")
            except Exception:  # noqa: BLE001
                pass
        ctk.CTkLabel(logo, text="VirtualLive", text_color=FG,
                     font=_font(19, "bold")).grid(row=0, column=1, sticky="w")
        ctk.CTkLabel(logo, text="голос + замена лиц", text_color=DIM,
                     font=_font(11)).grid(row=1, column=1, sticky="w")

        ctk.CTkLabel(side, text="РАЗДЕЛЫ", text_color=DIM, font=_font(10, "bold"),
                     anchor="w").grid(row=1, column=0, sticky="w", padx=22, pady=(18, 6))
        for i, (key, icon, title, sub) in enumerate(TABS, start=2):
            btn = ctk.CTkButton(
                side, text="   %s   %s" % (icon, title), anchor="w", height=44,
                corner_radius=10, fg_color="transparent", hover_color=CARD2,
                text_color=FG, font=_font(13, "bold"),
                command=lambda k=key: self.show_tab(k),
            )
            btn.grid(row=i, column=0, sticky="ew", padx=10, pady=2)
            self._nav[key] = btn

        # bottom: status + links
        foot = ctk.CTkFrame(side, fg_color="transparent")
        foot.grid(row=11, column=0, sticky="sew", padx=16, pady=(0, 14))
        foot.grid_columnconfigure(0, weight=1)
        self.status_dot = ctk.CTkLabel(foot, text="●  готово", text_color=DIM,
                                       font=_font(11), anchor="w")
        self.status_dot.grid(row=0, column=0, sticky="w", pady=(0, 4))
        ctk.CTkLabel(foot, text="v" + paths.APP_VERSION, text_color=DIM,
                     font=_font(10), anchor="w").grid(row=1, column=0, sticky="w")
        ctk.CTkButton(foot, text="GitHub проекта ↗", height=28, corner_radius=8,
                      fg_color="transparent", hover_color=CARD2, text_color=DIM,
                      font=_font(10), anchor="w",
                      command=lambda: plat.open_url(paths.APP_URL)).grid(row=2, column=0,
                                                                         sticky="ew", pady=(6, 0))

        # page container
        self.page = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        self.page.grid(row=0, column=1, sticky="nsew")
        self.page.grid_columnconfigure(0, weight=1)
        self.page.grid_rowconfigure(0, weight=1)
        self._page = self.page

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
            frame.grid(row=0, column=0, sticky="nsew")
        except Exception:  # noqa: BLE001
            pass
        self._current = key
        for k, btn in self._nav.items():
            try:
                active = k == key
                btn.configure(fg_color=(CARD2 if active else "transparent"),
                              text_color=(FG if active else DIM),
                              border_width=0)
            except Exception:  # noqa: BLE001
                pass
        self._set_status({"voice": "Голос", "faceswap": "Замена лиц",
                          "install": "Установка"}.get(key, "готово"), DIM)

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
                self._set_status("Не удалось начать вход: %s" % exc, BAD)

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
    def _set_status(self, text: str, color: str = DIM) -> None:
        try:
            self.status_dot.configure(text="●  " + text, text_color=color)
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
        box = ctk.CTkFrame(self.page, fg_color=CARD, corner_radius=14, border_width=1,
                           border_color=BAD)
        box.grid(row=0, column=0, sticky="nsew", padx=30, pady=30)
        box.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(box, text="Не удалось открыть раздел «%s»" % key, text_color=BAD,
                     font=_font(18, "bold")).grid(row=0, column=0, padx=24, pady=(24, 8))
        ctk.CTkLabel(box, text="%s: %s" % (type(exc).__name__, exc), text_color=FG,
                     font=_font(12), wraplength=820, justify="left").grid(row=1, column=0,
                                                                         padx=24, pady=(0, 8))
        ctk.CTkLabel(box, text=tb[-1800:], text_color=DIM,
                     font=ctk.CTkFont(family="Consolas", size=10), justify="left",
                     anchor="w", wraplength=820).grid(row=2, column=0, padx=24, pady=(0, 16))
        ctk.CTkButton(box, text="Повторить", command=lambda: self._retry_tab(key)).grid(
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
                    help="раздел, открываемый при запуске")
    ap.add_argument("--autostart", action="store_true", help="сразу запустить голос")
    ap.add_argument("--local", action="store_true", help="голос: только локальная GPU")
    ap.add_argument("--cloud", action="store_true", help="голос: только Colab T4")
    ap.add_argument("--monitor", action="store_true", help="голос: слышать себя")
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
