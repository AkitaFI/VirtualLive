# -*- coding: utf-8 -*-
"""VirtualLive · Замена лиц — встраиваемая вкладка (CustomTkinter 6.0).

``FaceSwapTab(master)`` — обычный ``ctk.CTkFrame``: его встраивает оболочка
VirtualLive (``vl/shell.py``) и вызывает ``shutdown()`` при закрытии окна.
Вкладка не вызывает title/geometry/iconbitmap/protocol/withdraw на себе; для
отдельного запуска есть ``faceswap_main.py`` / ``python fs_tab.py``.

Интерфейс на русском языке. Обработка запускается только по нажатию кнопок;
камера при открытии вкладки не запускается.
"""
from __future__ import annotations

import os
import queue
import sys
import threading
import time
import traceback
from typing import List, Optional

import customtkinter as ctk
from PIL import Image, ImageOps

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from engine import (  # noqa: E402
    BASE_DIR, IMAGE_EXTS, LOGS_DIR, OUTPUTS_DIR, SAMPLES_DIR, VIDEO_EXTS,
    FaceSwapEngine, SwapResult, imread_unicode, run_webcam,
    timestamp_name, unique_path,
)
from colab_backend import ColabT4Backend  # noqa: E402
try:
    from shared_backend import SharedColabBackend  # noqa: E402
except Exception:  # pragma: no cover - shared backend is optional
    SharedColabBackend = None  # type: ignore[assignment]
from dlc_look import LookOptions, to_look_options  # noqa: E402
from webcam_live import (  # noqa: E402
    run_webcam as run_webcam_live, list_cameras_detailed,
    physical_cameras, virtual_camera_available, virtual_camera_display_name,
    virtual_camera_receiver_hint,
)

# ---------------------------------------------------------------------------
# Палитра и шрифты (monochrome iOS-26 glass, see vl/theme.py)
# ---------------------------------------------------------------------------
_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)
from vl import i18n, theme  # noqa: E402
from vl.widgets import GlassProgressBar, GlassSegmentedButton  # noqa: E402

BG = theme.BG
CARD = theme.CARD
CARD_2 = theme.CARD_2
BORDER = theme.BORDER
TEXT = theme.FG
MUTED = theme.DIM
ACCENT = theme.ACCENT
ACCENT_HOVER = theme.ACCENT_HOVER
ACCENT_2 = theme.ACCENT
OK = theme.GOOD
WARN = theme.WARN
ERR = theme.BAD

FONT = "Segoe UI"


def _pick_font() -> str:
    """Prefer a platform-appropriate UI font (falls back to Tk default)."""
    try:
        if sys.platform.startswith("win"):
            return "Segoe UI"
        if sys.platform == "darwin":
            return "SF Pro Text"
        return "DejaVu Sans"
    except Exception:
        return FONT


def _pick_mono_font() -> str:
    if sys.platform.startswith("win"):
        return "Consolas"
    if sys.platform == "darwin":
        return "Menlo"
    return "DejaVu Sans Mono"


FONT = theme.UI_FONT
MONO_FONT = theme.MONO_FONT


def _font(size: int, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT, size=size, weight=weight)


def _tr(ru: str, *args) -> str:
    """Current-language text for a Russian literal (English is the default)."""
    return i18n.trf(ru, *args) if args else i18n.tr(ru)


def _t(ru: str, *args) -> str:
    return _tr(ru, *args)


def _provider_badge_text() -> str:
    """Human-readable provider list for the current OS (e.g. DirectML / CUDA / CPU)."""
    try:
        from engine import platform_name
        p = platform_name()
        if p == "windows":
            return "DirectML / CUDA / CPU"
        if p == "macos":
            return "CoreML / CPU"
        return "CUDA / CPU"
    except Exception:
        return "ONNX Runtime"


def _human_time(seconds: float) -> str:
    try:
        seconds = float(seconds)
    except Exception:
        return "?"
    m, s = divmod(int(round(seconds)), 60)
    if m:
        return f"{m}:{s:02d}"
    return f"{s} " + _t("с")


def _load_preview(path: str, max_w: int, max_h: int) -> Optional[Image.Image]:
    img = imread_unicode(path)
    if img is None:
        return None
    rgb = Image.fromarray(img[:, :, ::-1])
    rgb = ImageOps.contain(rgb, (max_w, max_h), Image.LANCZOS)
    return rgb


# ---------------------------------------------------------------------------
# Вкладка «Замена лиц» (встраивается в окно VirtualLive)
# ---------------------------------------------------------------------------
class FaceSwapTab(ctk.CTkFrame):
    """Embeddable face-swap tab: ``FaceSwapTab(master)`` + ``shutdown()``.

    The tab only builds widgets inside itself; it never calls window-level
    methods (title/geometry/minsize/iconbitmap/protocol/withdraw) on ``self``.
    The standalone entry point is ``faceswap_main.py`` (or ``python fs_tab.py``).
    """

    def __init__(self, master=None, **kwargs) -> None:
        kwargs.setdefault("fg_color", BG)
        super().__init__(master, **kwargs)

        # --- состояние ---
        self.engine: Optional[FaceSwapEngine] = None
        self.engine_lock = threading.Lock()
        self.source_path: Optional[str] = None
        self.source_faces: List[object] = []       # List[SourceFace]
        self.source_face_index = 0
        self.target_image_path: Optional[str] = None
        self.target_video_path: Optional[str] = None
        self._processing = False
        self._cancel_event = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._last_result: Optional[SwapResult] = None
        self._last_output: Optional[str] = None
        self._photo_preview: Optional[ctk.CTkImage] = None
        self._source_preview: Optional[ctk.CTkImage] = None
        self._webcam_thread: Optional[threading.Thread] = None
        self._webcam_stop: Optional[threading.Event] = None
        self._webcam_queue: "queue.Queue" = queue.Queue(maxsize=1)
        self._webcam_image: Optional[ctk.CTkImage] = None
        self._webcam_active = False
        self._cameras: List[int] = []
        self._status_var = ctk.StringVar(master=self, value=_t("Готово к работе"))
        self._events: "queue.Queue" = queue.Queue()
        self._tabs = [_t("Фото"), _t("Видео"), _t("Веб-камера")]
        self._tab_frames = {}
        self._mode = "photo"
        self._source_loading = False
        self._source_pending: Optional[str] = None
        self._source_request_id = 0
        self._last_dir: Optional[str] = None
        self._colab: Optional[object] = None
        self._where = "colab"
        self._cameras_detail: List[dict] = []
        self._shutdown_done = False
        self._poll_after_id = None
        self._webcam_after_id = None
        self._status_ru: Optional[str] = None
        self._status_arg: Optional[str] = None
        self._status_kind: str = "info"
        self._progress_target = 0.0
        self._progress_shown = 0.0
        self._progress_anim_id = None
        self._progress_pulse_id = None
        self._progress_pulsing = False
        self._retranslate_cbs: list = []
        self._lang_registered = False

        # Встраиваемая вкладка растягивается по родителю (grid).
        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_ui()
        self.report_callback_exception = self._on_tk_exception
        try:
            i18n.on_change(self._on_lang_changed)
            self._lang_registered = True
        except Exception:
            pass

        # Главный поток забирает события из очереди (потоки НЕ трогают Tk напрямую)
        self._poll_events()
        self._on_look_changed()
        self._refresh_where_hint()
        self._probe_colab_async()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        self._build_header()

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=18, pady=(6, 0))
        body.grid_columnconfigure(0, weight=0, minsize=380)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        self._build_left(body)
        self._build_right(body)
        self._build_footer()

    # ------------------------------------------------------------------ UI
    def _ui(self, ru: str, *args) -> str:
        """Localised UI string helper (English default, Russian on switch)."""
        return _t(ru, *args)

    def _on_lang_changed(self, _lang=None) -> None:
        self.retranslate()

    def retranslate(self) -> None:
        """Re-render all visible texts after a live language switch."""
        if getattr(self, "_shutdown_done", False):
            return
        try:
            for fn in list(getattr(self, "_retranslate_cbs", []) or []):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
            self._retranslate_segments()
            self._retranslate_dynamic()
        except Exception:  # noqa: BLE001
            pass

    def _retranslate_segments(self) -> None:
        """Re-label segmented controls / option menus and keep the selection."""
        for attr, pairs in (
            ("mode_seg", [(self._ui("Фото"), "photo"), (self._ui("Видео"), "video"),
                          (self._ui("Веб-камера"), "webcam")]),
            ("acc_seg", [(self._ui("Быстрее (320)"), "fast"),
                         (self._ui("Качественнее (640)"), "quality")]),
            ("which_seg", [(self._ui("Самое крупное"), "largest"),
                           (self._ui("Все лица"), "all")]),
            ("where_seg", [("Colab T4", "colab"), (self._ui("Локально"), "local")]),
            ("webcam_output_seg", [(self._ui("Превью в окне"), "preview"),
                                   (self._ui("Виртуальная камера"), "obs")]),
        ):
            seg = getattr(self, attr, None)
            if seg is None:
                continue
            try:
                cur = seg.get()
                new_vals = [p[0] for p in pairs]
                seg.configure(values=new_vals)
                # map the previous label (RU or EN) to the new label via index
                old_vals = [p[0] for p in self._seg_pairs_old(attr)]
                if cur in old_vals:
                    seg.set(new_vals[old_vals.index(cur)])
                elif cur in new_vals:
                    seg.set(cur)
            except Exception:  # noqa: BLE001
                pass
        # option menus: mask + camera picker
        try:
            cur = self.mask_menu.get()
            vals = [self._ui("DLC (мягкий овал)"), self._ui("Мягкая (наша)"),
                    self._ui("Мультибэнд (наша)")]
            self.mask_menu.configure(values=vals)
            low = (cur or "").lower()
            if low.startswith("dlc"):
                self.mask_menu.set(vals[0])
            elif low.startswith("soft") or low.startswith("мягк"):
                self.mask_menu.set(vals[1])
            elif low.startswith("multi") or low.startswith("мульт"):
                self.mask_menu.set(vals[2])
        except Exception:  # noqa: BLE001
            pass
        try:
            cur = self.face_selector.get()
            if cur and cur.startswith(("Лицо ", "Face ")):
                try:
                    idx = int(cur.split()[1]) - 1
                except Exception:  # noqa: BLE001
                    idx = 0
                if 0 <= idx < len(self.source_faces):
                    f = self.source_faces[idx]
                    self.face_selector.configure(values=[
                        self._ui("Лицо %d (%s px², %.2f)") % (i + 1, ff.area, ff.score)
                        for i, ff in enumerate(self.source_faces)])
                    self.face_selector.set(self._ui("Лицо %d (%s px², %.2f)")
                                           % (idx + 1, f.area, f.score))
        except Exception:  # noqa: BLE001
            pass
        try:
            cur = self.camera_menu.get()
            new_vals = [v.replace("Камера ", "Camera ") if i18n.is_en()
                        else v.replace("Camera ", "Камера ")
                        for v in list(self.camera_menu.cget("values") or [])]
            if new_vals:
                new_cur = (cur.replace("Камера ", "Camera ") if i18n.is_en()
                           else cur.replace("Camera ", "Камера "))
                self.camera_menu.configure(values=new_vals)
                self.camera_menu.set(new_cur)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _seg_pairs_old(attr: str):
        """Previous-language label pairs for a segmented control (for re-mapping)."""
        if i18n.is_en():
            # switching to EN: old values were RU
            return {"mode_seg": ["Фото", "Видео", "Веб-камера"],
                    "acc_seg": ["Быстрее (320)", "Качественнее (640)"],
                    "which_seg": ["Самое крупное", "Все лица"],
                    "where_seg": ["Colab T4", "Локально"],
                    "webcam_output_seg": ["Превью в окне", "Виртуальная камера"]}.get(attr, [])
        return {"mode_seg": ["Photo", "Video", "Webcam"],
                "acc_seg": ["Faster (320)", "Better (640)"],
                "which_seg": ["Largest", "All faces"],
                "where_seg": ["Colab T4", "Local"],
                "webcam_output_seg": ["Preview in window", "Virtual camera"]}.get(attr, [])

    def _retranslate_dynamic(self) -> None:
        """Re-render dynamic pieces (status line, hints, badges, look labels)."""
        try:
            self._on_look_changed()
        except Exception:  # noqa: BLE001
            pass
        try:
            st = getattr(self, "_colab_st", None)
            if st is not None:
                self._on_colab_status(st)
            else:
                self._refresh_where_hint()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._refresh_webcam_hint()
        except Exception:  # noqa: BLE001
            pass
        try:
            ru = getattr(self, "_status_ru", None)
            if ru:
                arg = getattr(self, "_status_arg", None)
                text = self._ui(ru, arg) if arg is not None else self._ui(ru)
                self._status_var.set(text)
        except Exception:  # noqa: BLE001
            pass
        try:
            if not self.source_path:
                self.source_preview.configure(text=self._ui("Фото не выбрано\n\nНажмите «Загрузить фото лица…»"))
                self.source_status.configure(text=self._ui("Лицо не выбрано"))
            elif not self.source_faces:
                self.source_status.configure(text=self._ui("Лицо не выбрано"))
            if not self.target_image_path:
                self.photo_preview.configure(text=self._ui("Целевое фото не выбрано\n\nНажмите «Выбрать фото…»"))
            if not self.target_video_path:
                self.video_preview.configure(text=self._ui("Целевое видео не выбрано\n\nНажмите «Выбрать видео…»"))
            if not self._webcam_active:
                self.webcam_preview.configure(
                    text=self._ui("Камера не запущена\n\nВыберите камеру, способ вывода и нажмите «Запустить камеру»"))
        except Exception:  # noqa: BLE001
            pass
        try:
            self._check_enable_webcam()
        except Exception:  # noqa: BLE001
            pass
        try:
            if getattr(self, "_mode", "photo") == "photo":
                self._on_mode_changed(self.mode_seg.get())
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ UI
    def _build_header(self) -> None:
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, columnspan=2, sticky="ew", padx=26, pady=(16, 6))
        header.grid_columnconfigure(1, weight=1)

        icon_path = os.path.join(BASE_DIR, "faceswap_icon.png")
        if os.path.isfile(icon_path):
            try:
                pil = theme.mono_image(Image.open(icon_path).convert("RGBA"))
                self._header_icon = ctk.CTkImage(light_image=pil, dark_image=pil, size=(44, 44))
                ctk.CTkLabel(header, image=self._header_icon, text="").grid(
                    row=0, column=0, rowspan=2, padx=(0, 12), sticky="w"
                )
            except Exception:
                pass

        self._header_title = ctk.CTkLabel(
            header, text=self._ui("VirtualLive · Замена лиц"), font=_font(26, "bold"), text_color=TEXT
        )
        self._header_title.grid(row=0, column=1, sticky="w")
        self._header_sub = ctk.CTkLabel(
            header,
            text=self._ui("Замена лиц на фото и видео — локально или на общем Colab T4"),
            font=_font(12), text_color=MUTED,
        )
        self._header_sub.grid(row=1, column=1, sticky="w")
        self._retranslate_cbs.append(lambda: self._header_title.configure(
            text=self._ui("VirtualLive · Замена лиц")))
        self._retranslate_cbs.append(lambda: self._header_sub.configure(
            text=self._ui("Замена лиц на фото и видео — локально или на общем Colab T4")))

        self.provider_badge = ctk.CTkLabel(
            header, text=_provider_badge_text(), font=_font(11), text_color=MUTED,
            fg_color=CARD, corner_radius=16, padx=14, pady=6,
            border_width=1, border_color=BORDER,
        )
        self.provider_badge.grid(row=0, column=2, rowspan=2, sticky="e")

    def _card(self, parent, **kw) -> ctk.CTkFrame:
        """Rounded glass card."""
        opts = theme.card_kwargs(corner_radius=theme.RADIUS_CARD)
        opts.update(kw)
        return ctk.CTkFrame(parent, **opts)

    def _btn(self, parent, ru: str, command, *, primary: bool = False,
             height: int = 38, width: Optional[int] = None, size: int = 12,
             **kw) -> ctk.CTkButton:
        opts = theme.pill_kwargs(primary=primary, height=height, font=_font(size, "bold"))
        if width is not None:
            opts["width"] = width
        opts.update(kw)
        return ctk.CTkButton(parent, text=self._ui(ru), command=command, **opts)

    def _lbl(self, parent, ru: str, **kw) -> ctk.CTkLabel:
        kw.setdefault("text_color", TEXT)
        kw.setdefault("font", _font(12))
        return ctk.CTkLabel(parent, text=self._ui(ru), **kw)

    def _build_left(self, parent) -> None:
        # Scrollable so the DLC-look controls fit even on a 1080x740 window.
        left = ctk.CTkScrollableFrame(
            parent, fg_color="transparent", width=376,
            scrollbar_button_color=theme.SCROLLBAR,
            scrollbar_button_hover_color=theme.SCROLLBAR_HOVER,
        )
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        left.grid_columnconfigure(0, weight=1)

        # --- карточка источника ---
        card = self._card(left)
        card.grid(row=0, column=0, sticky="ew")
        card.grid_columnconfigure(0, weight=1)

        t = self._lbl(card, "Лицо-источник", font=_font(17, "bold"))
        t.grid(row=0, column=0, sticky="w", padx=18, pady=(16, 0))
        self._retranslate_cbs.append(lambda: t.configure(text=self._ui("Лицо-источник")))
        s = self._lbl(card, "Чьё лицо будем подставлять", font=_font(11), text_color=MUTED)
        s.grid(row=1, column=0, sticky="w", padx=18, pady=(0, 10))
        self._retranslate_cbs.append(lambda: s.configure(text=self._ui("Чьё лицо будем подставлять")))

        self.source_preview = ctk.CTkLabel(
            card, text=self._ui("Фото не выбрано\n\nНажмите «Загрузить фото лица…»"),
            font=_font(12), text_color=MUTED, fg_color=CARD_2, corner_radius=18,
            height=250, width=320, justify="center",
            border_width=1, border_color=theme.BORDER_SOFT,
        )
        self.source_preview.grid(row=2, column=0, sticky="ew", padx=18, pady=(0, 12))
        self._retranslate_cbs.append(lambda: (
            self.source_preview.configure(text=self._ui("Фото не выбрано\n\nНажмите «Загрузить фото лица…»"))
            if not self.source_path else None))

        self.btn_source = self._btn(card, "Загрузить фото лица…", self._on_pick_source,
                                    primary=True, height=42, size=13)
        self.btn_source.grid(row=3, column=0, sticky="ew", padx=18, pady=(0, 10))
        self._retranslate_cbs.append(lambda: self.btn_source.configure(
            text=self._ui("Заменить фото лица…") if self.source_path else self._ui("Загрузить фото лица…")))

        self.source_status = ctk.CTkLabel(
            card, text=self._ui("Лицо не выбрано"), font=_font(12), text_color=MUTED,
            anchor="w", justify="left",
        )
        self.source_status.grid(row=4, column=0, sticky="ew", padx=18, pady=(0, 4))

        self.face_selector_frame = ctk.CTkFrame(card, fg_color="transparent")
        self.face_selector_frame.grid(row=5, column=0, sticky="ew", padx=18, pady=(0, 14))
        self.face_selector_frame.grid_columnconfigure(1, weight=1)
        fsl = self._lbl(self.face_selector_frame, "Какое лицо взять:", font=_font(12),
                        text_color=MUTED)
        fsl.grid(row=0, column=0, sticky="w", padx=(0, 8))
        self._retranslate_cbs.append(lambda: fsl.configure(text=self._ui("Какое лицо взять:")))
        self.face_selector = ctk.CTkOptionMenu(
            self.face_selector_frame, values=[self._ui("Лицо 1")],
            **theme.menu_kwargs(height=34, corner_radius=17, font=_font(12)),
            command=self._on_face_selected,
        )
        self.face_selector.grid(row=0, column=1, sticky="ew")
        self.face_selector_frame.grid_remove()

        # --- настройки ---
        settings = self._card(left)
        settings.grid(row=1, column=0, sticky="ew", pady=(14, 0))
        settings.grid_columnconfigure(1, weight=1)

        stitle = self._lbl(settings, "Настройки", font=_font(15, "bold"))
        stitle.grid(row=0, column=0, columnspan=2, sticky="w", padx=18, pady=(14, 8))
        self._retranslate_cbs.append(lambda: stitle.configure(text=self._ui("Настройки")))

        def _srow(ru: str, row: int, sticky: str = "w") -> ctk.CTkLabel:
            lbl = self._lbl(settings, ru, font=_font(12), text_color=MUTED)
            lbl.grid(row=row, column=0, sticky=sticky, padx=18, pady=5)
            self._retranslate_cbs.append(lambda w=lbl, k=ru: w.configure(text=self._ui(k)))
            return lbl

        _srow("Точность детекции", 1)
        self.acc_seg = GlassSegmentedButton(
            settings, values=[self._ui("Быстрее (320)"), self._ui("Качественнее (640)")],
            font=_font(11, "bold"), command=self._on_accuracy_changed,
            **theme.seg_kwargs(height=34, corner_radius=17),
        )
        self.acc_seg.set(self._ui("Качественнее (640)"))
        self.acc_seg.grid(row=1, column=1, sticky="ew", padx=(8, 18), pady=5)

        _srow("Какие лица менять", 2)
        self.which_seg = GlassSegmentedButton(
            settings, values=[self._ui("Самое крупное"), self._ui("Все лица")],
            font=_font(11, "bold"),
            **theme.seg_kwargs(height=34, corner_radius=17),
        )
        self.which_seg.set(self._ui("Самое крупное"))
        self.which_seg.grid(row=2, column=1, sticky="ew", padx=(8, 18), pady=5)

        _srow("Где считать", 3)
        self.where_seg = GlassSegmentedButton(
            settings, values=["Colab T4", self._ui("Локально")],
            font=_font(11, "bold"), command=self._on_where_changed,
            **theme.seg_kwargs(height=34, corner_radius=17),
        )
        self.where_seg.set("Colab T4")
        self.where_seg.grid(row=3, column=1, sticky="ew", padx=(8, 18), pady=5)

        _srow("Улучшение лица", 4)
        self.enh_switch = ctk.CTkSwitch(
            settings, text=self._ui("GFPGAN-1024 (на Colab — быстро)"), font=_font(12),
            onvalue=True, offvalue=False, command=self._on_enhancer_changed,
            **theme.switch_kwargs(),
        )
        self.enh_switch.grid(row=4, column=1, sticky="w", padx=(8, 18), pady=(5, 8))
        self._retranslate_cbs.append(lambda: self.enh_switch.configure(
            text=self._ui("GFPGAN-1024 (на Colab — быстро)")))
        # On Colab GFPGAN is effectively free; locally it is slow on 4 GB -> off by default.
        self.enh_switch.select()

        self.where_hint = ctk.CTkLabel(
            settings, text="", font=_font(10), text_color=MUTED,
            anchor="w", justify="left", wraplength=330,
        )
        self.where_hint.grid(row=5, column=0, columnspan=2, sticky="ew", padx=18, pady=(0, 12))

        # --- внешний вид (Deep-Live-Cam) ---
        look = self._card(left)
        look.grid(row=2, column=0, sticky="ew", pady=(14, 0))
        look.grid_columnconfigure(1, weight=1)
        ltitle = self._lbl(look, "Внешний вид (Deep-Live-Cam)", font=_font(15, "bold"))
        ltitle.grid(row=0, column=0, columnspan=3, sticky="w", padx=18, pady=(14, 2))
        self._retranslate_cbs.append(lambda: ltitle.configure(
            text=self._ui("Внешний вид (Deep-Live-Cam)")))
        ldesc = self._lbl(look, "Настоящий пайплайн Deep-Live-Cam: маска, лоб, рот, Poisson, прозрачность и резкость.",
                          font=_font(10), text_color=MUTED, wraplength=330, justify="left",
                          anchor="w")
        ldesc.grid(row=1, column=0, columnspan=3, sticky="w", padx=18, pady=(0, 8))
        self._retranslate_cbs.append(lambda: ldesc.configure(
            text=self._ui("Настоящий пайплайн Deep-Live-Cam: маска, лоб, рот, Poisson, прозрачность и резкость.")))

        def _row_label(ru, row):
            lbl = self._lbl(look, ru, font=_font(12), text_color=MUTED)
            lbl.grid(row=row, column=0, sticky="w", padx=18, pady=4)
            self._retranslate_cbs.append(lambda w=lbl, k=ru: w.configure(text=self._ui(k)))
            return lbl

        _row_label("Маска вклейки", 2)
        self.mask_menu = ctk.CTkOptionMenu(
            look, values=[self._ui("DLC (мягкий овал)"), self._ui("Мягкая (наша)"),
                          self._ui("Мультибэнд (наша)")],
            **theme.menu_kwargs(height=34, corner_radius=17, font=_font(11)),
            command=lambda v: self._log(self._ui("Маска вклейки: %s", v)),
        )
        self.mask_menu.set(self._ui("DLC (мягкий овал)"))
        self.mask_menu.grid(row=2, column=1, columnspan=2, sticky="ew", padx=(8, 18), pady=4)

        _row_label("Свой лоб (0 — выкл)", 3)
        self.forehead_slider = ctk.CTkSlider(
            look, from_=0, to=100, number_of_steps=100, command=self._on_look_changed,
            **theme.slider_kwargs(),
        )
        self.forehead_slider.set(0)
        self.forehead_slider.grid(row=3, column=1, sticky="ew", padx=(8, 4), pady=4)
        self.forehead_val = ctk.CTkLabel(look, text=self._ui("выкл"), font=_font(11),
                                         text_color=TEXT, width=50)
        self.forehead_val.grid(row=3, column=2, sticky="e", padx=(0, 14))

        self.mouth_switch = ctk.CTkSwitch(
            look, text=self._ui("Сохранять свой рот"), font=_font(12),
            onvalue=True, offvalue=False, command=self._on_mouth_toggled,
            **theme.switch_kwargs(),
        )
        self.mouth_switch.grid(row=4, column=0, columnspan=3, sticky="w", padx=18, pady=(8, 0))
        self._retranslate_cbs.append(lambda: self.mouth_switch.configure(
            text=self._ui("Сохранять свой рот")))
        self.mouth_slider = ctk.CTkSlider(
            look, from_=0, to=100, number_of_steps=100, command=self._on_look_changed,
            **theme.slider_kwargs(),
        )
        self.mouth_slider.set(100)
        self.mouth_slider.grid(row=5, column=1, sticky="ew", padx=(8, 4), pady=4)
        self.mouth_val = ctk.CTkLabel(look, text="100", font=_font(11), text_color=TEXT, width=50)
        self.mouth_val.grid(row=5, column=2, sticky="e", padx=(0, 14))

        self.poisson_switch = ctk.CTkSwitch(
            look, text=self._ui("Poisson-вклейка (бесшовные края)"), font=_font(12),
            onvalue=True, offvalue=False, command=self._on_look_changed,
            **theme.switch_kwargs(),
        )
        self.poisson_switch.grid(row=6, column=0, columnspan=3, sticky="w", padx=18, pady=4)
        self._retranslate_cbs.append(lambda: self.poisson_switch.configure(
            text=self._ui("Poisson-вклейка (бесшовные края)")))

        _row_label("Прозрачность", 7)
        self.opacity_slider = ctk.CTkSlider(
            look, from_=10, to=100, number_of_steps=90, command=self._on_look_changed,
            **theme.slider_kwargs(),
        )
        self.opacity_slider.set(100)
        self.opacity_slider.grid(row=7, column=1, sticky="ew", padx=(8, 4), pady=4)
        self.opacity_val = ctk.CTkLabel(look, text="100%", font=_font(11), text_color=TEXT, width=50)
        self.opacity_val.grid(row=7, column=2, sticky="e", padx=(0, 14))

        _row_label("Резкость", 8)
        self.sharpness_slider = ctk.CTkSlider(
            look, from_=0, to=50, number_of_steps=50, command=self._on_look_changed,
            **theme.slider_kwargs(),
        )
        self.sharpness_slider.set(0)
        self.sharpness_slider.grid(row=8, column=1, sticky="ew", padx=(8, 4), pady=4)
        self.sharpness_val = ctk.CTkLabel(look, text="0.0", font=_font(11), text_color=TEXT, width=50)
        self.sharpness_val.grid(row=8, column=2, sticky="e", padx=(0, 14))

        self.color_switch = ctk.CTkSwitch(
            look, text=self._ui("Подгонять цвет под цель (LAB)"), font=_font(12),
            onvalue=True, offvalue=False, command=self._on_look_changed,
            **theme.switch_kwargs(),
        )
        self.color_switch.grid(row=9, column=0, columnspan=3, sticky="w", padx=18, pady=4)
        self._retranslate_cbs.append(lambda: self.color_switch.configure(
            text=self._ui("Подгонять цвет под цель (LAB)")))

        self.interp_switch = ctk.CTkSwitch(
            look, text=self._ui("Плавность кадров (интерполяция, видео/камера)"), font=_font(12),
            onvalue=True, offvalue=False, command=self._on_look_changed,
            **theme.switch_kwargs(),
        )
        self.interp_switch.grid(row=10, column=0, columnspan=3, sticky="w", padx=18, pady=(8, 0))
        self._retranslate_cbs.append(lambda: self.interp_switch.configure(
            text=self._ui("Плавность кадров (интерполяция, видео/камера)")))
        _row_label("Сила плавности", 11)
        self.interp_slider = ctk.CTkSlider(
            look, from_=5, to=60, number_of_steps=55, command=self._on_look_changed,
            **theme.slider_kwargs(),
        )
        self.interp_slider.set(20)
        self.interp_slider.grid(row=11, column=1, sticky="ew", padx=(8, 4), pady=(4, 14))
        self.interp_val = ctk.CTkLabel(look, text="0.20", font=_font(11), text_color=TEXT, width=50)
        self.interp_val.grid(row=11, column=2, sticky="e", padx=(0, 14), pady=(4, 14))

        note = self._lbl(
            left,
            "Модели: InsightFace buffalo_l + inswapper_128 (non-commercial research).\n"
            "Colab T4 — ОБЩИЙ с голосовым ченджером: одна T4 и один туннель на оба приложения.\n"
            "Локально данные никуда не уходят.",
            font=_font(10), text_color=MUTED, justify="left", anchor="w", wraplength=340,
        )
        note.grid(row=3, column=0, sticky="ew", padx=4, pady=(12, 14))
        self._retranslate_cbs.append(lambda: note.configure(text=self._ui(
            "Модели: InsightFace buffalo_l + inswapper_128 (non-commercial research).\n"
            "Colab T4 — ОБЩИЙ с голосовым ченджером: одна T4 и один туннель на оба приложения.\n"
            "Локально данные никуда не уходят.")))

    def _build_right(self, parent) -> None:
        right = ctk.CTkFrame(parent, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(0, weight=1)

        card = self._card(right)
        card.grid(row=0, column=0, sticky="nsew")
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(1, weight=1)

        self.mode_seg = GlassSegmentedButton(
            card, values=self._tabs,
            command=self._on_mode_changed,
            **theme.seg_kwargs(height=42, corner_radius=21, font=_font(13, "bold")),
        )
        self.mode_seg.set(self._tabs[0])
        self.mode_seg.grid(row=0, column=0, sticky="ew", padx=18, pady=(16, 10))

        self.tab_container = ctk.CTkFrame(card, fg_color="transparent")
        self.tab_container.grid(row=1, column=0, sticky="nsew", padx=18, pady=(0, 8))
        self.tab_container.grid_columnconfigure(0, weight=1)
        self.tab_container.grid_rowconfigure(0, weight=1)

        self._tab_frames[self._tabs[0]] = self._build_photo_tab(self.tab_container)
        self._tab_frames[self._tabs[1]] = self._build_video_tab(self.tab_container)
        self._tab_frames[self._tabs[2]] = self._build_webcam_tab(self.tab_container)
        for name, frame in self._tab_frames.items():
            frame.grid(row=0, column=0, sticky="nsew")
            frame.grid_remove()
        self._tab_frames[self._tabs[0]].grid()

        # --- действия / прогресс / лог ---
        actions = ctk.CTkFrame(card, fg_color="transparent")
        actions.grid(row=2, column=0, sticky="ew", padx=18, pady=(0, 4))
        actions.grid_columnconfigure(0, weight=1)

        self.progress = GlassProgressBar(actions, height=10)
        self.progress.snap(0)
        self.progress.grid(row=0, column=0, sticky="ew", pady=(4, 8))

        status_row = ctk.CTkFrame(actions, fg_color="transparent")
        status_row.grid(row=1, column=0, sticky="ew")
        status_row.grid_columnconfigure(0, weight=1)
        self.status_label = ctk.CTkLabel(
            status_row, textvariable=self._status_var, font=_font(12), text_color=TEXT,
            anchor="w", justify="left", wraplength=560,
        )
        self.status_label.grid(row=0, column=0, sticky="w")
        self.btn_cancel = self._btn(status_row, "Отменить", self._on_cancel, height=34,
                                    width=110, size=11, state="disabled",
                                    fg_color=theme.BTN_FILL, hover_color=theme.BTN_HOVER,
                                    text_color_disabled=theme.DIM_2)
        self.btn_cancel.grid(row=0, column=1, padx=(8, 0))
        self._retranslate_cbs.append(lambda: self.btn_cancel.configure(text=self._ui("Отменить")))

        self.btn_open_folder = self._btn(status_row, "Открыть папку с результатом",
                                         self._open_outputs, height=34, width=230, size=11)
        self.btn_open_folder.grid(row=0, column=2, padx=(8, 0))
        self._retranslate_cbs.append(lambda: self.btn_open_folder.configure(
            text=self._ui("Открыть папку с результатом")))

        self.log_box = ctk.CTkTextbox(
            card, height=96, font=ctk.CTkFont(family=MONO_FONT, size=11),
            fg_color=theme.TEXTBOX_BG, text_color=theme.TEXTBOX_FG, corner_radius=14,
            border_width=1, border_color=theme.BORDER_SOFT, wrap="word",
        )
        self.log_box.grid(row=3, column=0, sticky="ew", padx=18, pady=(8, 16))
        self.log_box.configure(state="disabled")

    # ------------------------------------------------------------ вкладки
    def _build_photo_tab(self, parent) -> ctk.CTkFrame:
        f = ctk.CTkFrame(parent, fg_color="transparent")
        f.grid_columnconfigure(0, weight=1)

        self.photo_preview = ctk.CTkLabel(
            f, text=self._ui("Целевое фото не выбрано\n\nНажмите «Выбрать фото…»"),
            font=_font(12), text_color=MUTED, fg_color=CARD_2, corner_radius=18,
            height=330, justify="center",
            border_width=1, border_color=theme.BORDER_SOFT,
        )
        self.photo_preview.grid(row=0, column=0, sticky="nsew", pady=(0, 12))
        f.grid_rowconfigure(0, weight=1)
        self._retranslate_cbs.append(lambda: (
            self.photo_preview.configure(text=self._ui("Целевое фото не выбрано\n\nНажмите «Выбрать фото…»"))
            if not self.target_image_path else None))

        row = ctk.CTkFrame(f, fg_color="transparent")
        row.grid(row=1, column=0, sticky="ew")
        row.grid_columnconfigure(0, weight=1)
        b1 = self._btn(row, "Выбрать фото…", self._on_pick_target_image, height=40)
        b1.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self._retranslate_cbs.append(lambda: b1.configure(text=self._ui("Выбрать фото…")))
        self.btn_swap_photo = self._btn(row, "Поменять лица", self.start_photo_swap,
                                        primary=True, height=40, size=13)
        self.btn_swap_photo.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        self._retranslate_cbs.append(lambda: self.btn_swap_photo.configure(
            text=self._ui("Поменять лица")))

        hint = self._lbl(f, "Результат сохранится в папку outputs с датой и временем.",
                         font=_font(10), text_color=MUTED)
        hint.grid(row=2, column=0, sticky="w", pady=(8, 0))
        self._retranslate_cbs.append(lambda: hint.configure(
            text=self._ui("Результат сохранится в папку outputs с датой и временем.")))
        return f

    def _build_video_tab(self, parent) -> ctk.CTkFrame:
        f = ctk.CTkFrame(parent, fg_color="transparent")
        f.grid_columnconfigure(0, weight=1)
        f.grid_rowconfigure(0, weight=1)

        self.video_preview = ctk.CTkLabel(
            f, text=self._ui("Целевое видео не выбрано\n\nНажмите «Выбрать видео…»"),
            font=_font(12), text_color=MUTED, fg_color=CARD_2, corner_radius=18,
            height=330, justify="center",
            border_width=1, border_color=theme.BORDER_SOFT,
        )
        self.video_preview.grid(row=0, column=0, sticky="nsew", pady=(0, 8))
        self._retranslate_cbs.append(lambda: (
            self.video_preview.configure(text=self._ui("Целевое видео не выбрано\n\nНажмите «Выбрать видео…»"))
            if not self.target_video_path else None))

        self.video_info = ctk.CTkLabel(
            f, text="", font=_font(11), text_color=MUTED, anchor="w", justify="left",
        )
        self.video_info.grid(row=1, column=0, sticky="ew", pady=(0, 8))

        row = ctk.CTkFrame(f, fg_color="transparent")
        row.grid(row=2, column=0, sticky="ew")
        row.grid_columnconfigure(0, weight=1)
        b1 = self._btn(row, "Выбрать видео…", self._on_pick_target_video, height=40)
        b1.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self._retranslate_cbs.append(lambda: b1.configure(text=self._ui("Выбрать видео…")))
        self.btn_swap_video = self._btn(row, "Обработать видео", self.start_video_swap,
                                        primary=True, height=40, size=13)
        self.btn_swap_video.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        self._retranslate_cbs.append(lambda: self.btn_swap_video.configure(
            text=self._ui("Обработать видео")))

        hint = self._lbl(
            f,
            "Звук сохраняется (ffmpeg). Colab T4: ~10 fps на видео; локально ~0.7–1 fps на 4 ГБ GPU. "
            "Кнопка «Отменить» останавливает обработку.",
            font=_font(10), text_color=MUTED, wraplength=680, justify="left",
        )
        hint.grid(row=3, column=0, sticky="w", pady=(8, 0))
        self._retranslate_cbs.append(lambda: hint.configure(text=self._ui(
            "Звук сохраняется (ffmpeg). Colab T4: ~10 fps на видео; локально ~0.7–1 fps на 4 ГБ GPU. "
            "Кнопка «Отменить» останавливает обработку.")))
        return f

    def _build_webcam_tab(self, parent) -> ctk.CTkFrame:
        f = ctk.CTkFrame(parent, fg_color="transparent")
        f.grid_columnconfigure(0, weight=1)
        f.grid_rowconfigure(1, weight=1)

        note = self._lbl(
            f,
            "Экспериментально: замена лица в реальном времени. "
            "На 4 ГБ GPU лицо обновляется примерно 2–4 раза в секунду "
            "(асинхронный свап), превью идёт быстрее. Камера может отсутствовать — "
            "тогда появится сообщение.",
            font=_font(11), text_color=WARN, wraplength=680, justify="left", anchor="w",
        )
        note.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self._retranslate_cbs.append(lambda: note.configure(text=self._ui(
            "Экспериментально: замена лица в реальном времени. "
            "На 4 ГБ GPU лицо обновляется примерно 2–4 раза в секунду "
            "(асинхронный свап), превью идёт быстрее. Камера может отсутствовать — "
            "тогда появится сообщение.")))

        self.webcam_preview = ctk.CTkLabel(
            f, text=self._ui("Камера не запущена\n\nВыберите камеру, способ вывода и нажмите «Запустить камеру»"),
            font=_font(12), text_color=MUTED, fg_color=CARD_2, corner_radius=18,
            height=330, justify="center",
            border_width=1, border_color=theme.BORDER_SOFT,
        )
        self.webcam_preview.grid(row=1, column=0, sticky="nsew", pady=(0, 8))

        out_row = ctk.CTkFrame(f, fg_color="transparent")
        out_row.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        out_row.grid_columnconfigure(1, weight=1)
        outl = self._lbl(out_row, "Вывод:", font=_font(12), text_color=MUTED)
        outl.grid(row=0, column=0, padx=(0, 8))
        self._retranslate_cbs.append(lambda: outl.configure(text=self._ui("Вывод:")))
        self.webcam_output_seg = GlassSegmentedButton(
            out_row, values=[self._ui("Превью в окне"), self._ui("Виртуальная камера")],
            font=_font(12), command=self._on_webcam_output_changed,
            **theme.seg_kwargs(height=36, corner_radius=18),
        )
        self.webcam_output_seg.set(self._ui("Превью в окне"))
        self.webcam_output_seg.grid(row=0, column=1, sticky="ew")

        self.webcam_hint = ctk.CTkLabel(
            f, text=virtual_camera_receiver_hint(),
            font=_font(10), text_color=MUTED, wraplength=680, justify="left", anchor="w",
        )
        self.webcam_hint.grid(row=3, column=0, sticky="ew", pady=(0, 8))

        row = ctk.CTkFrame(f, fg_color="transparent")
        row.grid(row=4, column=0, sticky="ew")
        row.grid_columnconfigure(1, weight=1)
        caml = self._lbl(row, "Камера:", font=_font(12), text_color=MUTED)
        caml.grid(row=0, column=0, padx=(0, 8))
        self._retranslate_cbs.append(lambda: caml.configure(text=self._ui("Камера:")))
        self.camera_menu = ctk.CTkOptionMenu(
            row, values=[self._ui("Камера 0")], width=180,
            **theme.menu_kwargs(height=36, corner_radius=18, font=_font(12)),
        )
        self.camera_menu.grid(row=0, column=1, sticky="w")
        bfind = self._btn(row, "Найти камеры", self._on_detect_cameras, height=36, width=140,
                          size=11)
        bfind.grid(row=0, column=2, padx=(8, 8))
        self._retranslate_cbs.append(lambda: bfind.configure(text=self._ui("Найти камеры")))
        self.btn_webcam = self._btn(row, "Запустить камеру", self._on_webcam_button,
                                    primary=True, height=38, size=13)
        self.btn_webcam.grid(row=0, column=3, sticky="e")
        return f

    # -------------------------------------------------------------- footer
    def _build_footer(self) -> None:
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=2, column=0, columnspan=2, sticky="ew", padx=26, pady=(8, 12))
        footer.grid_columnconfigure(0, weight=1)
        self._footer_lbl = ctk.CTkLabel(
            footer,
            text=self._ui("InsightFace 2.2 · inswapper_128 · ONNX Runtime "
                          + _provider_badge_text() + " · "
                          "модели: non-commercial research use only"),
            font=_font(10), text_color=MUTED,
        )
        self._footer_lbl.grid(row=0, column=0, sticky="w")
        self._retranslate_cbs.append(lambda: self._footer_lbl.configure(
            text=self._ui("InsightFace 2.2 · inswapper_128 · ONNX Runtime "
                          + _provider_badge_text() + " · "
                          "модели: non-commercial research use only")))

    # ------------------------------------------------------------ helpers
    def _log(self, message: str) -> None:
        """Append a line to the on-screen log (auto-translated to EN by default)."""
        ts = time.strftime("%H:%M:%S")
        ui_msg = i18n.auto(str(message))
        try:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", f"[{ts}] {ui_msg}\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        except Exception:
            pass

    def _set_status(self, text: str, color: str = TEXT, log: bool = True) -> None:
        """Set the status line; the text is auto-translated for the UI language.

        The original Russian template (plus the first extra argument, if any) is
        remembered so a live language switch can re-render the current status.
        """
        ui_text = i18n.auto(str(text))
        self._status_ru = str(text)
        self._status_arg = None
        self._status_color = color
        try:
            self._status_var.set(ui_text)
            self.status_label.configure(text_color=color)
        except Exception:
            pass
        if log:
            self._log(ui_text)

    def _set_progress(self, value: float, text: str = "") -> None:
        """Smoothly animate the progress bar (and update the status text)."""
        try:
            v = max(0.0, min(1.0, float(value)))
        except Exception:
            v = 0.0
        self._progress_target = v
        if self._progress_anim_id is None:
            self._animate_progress()
        if 0.0 < v < 1.0:
            self._start_progress_pulse()
        else:
            self._stop_progress_pulse()
        if text:
            self._set_status(text, self._status_color, log=False)

    def _animate_progress(self) -> None:
        self._progress_anim_id = None
        if getattr(self, "_shutdown_done", False):
            return
        diff = self._progress_target - self._progress_shown
        if abs(diff) < 0.004:
            self._progress_shown = self._progress_target
            try:
                self.progress.set(self._progress_shown)
            except Exception:
                pass
            return
        self._progress_shown += diff * 0.3
        try:
            self.progress.set(self._progress_shown)
            self._progress_anim_id = self.after(30, self._animate_progress)
        except Exception:
            self._progress_anim_id = None

    def _start_progress_pulse(self) -> None:
        if self._progress_pulsing or getattr(self, "_shutdown_done", False):
            return
        self._progress_pulsing = True
        self._pulse_phase = 0.0
        self._pulse_tick()

    def _pulse_tick(self) -> None:
        self._progress_pulse_id = None
        if not self._progress_pulsing or getattr(self, "_shutdown_done", False):
            return
        import math
        self._pulse_phase += 0.2
        k = 0.5 + 0.5 * math.sin(self._pulse_phase)
        try:
            self.progress.configure(progress_color=theme.mix(theme.PROGRESS_FILL, "#ffffff", 0.25 + 0.75 * k))
            self._progress_pulse_id = self.after(80, self._pulse_tick)
        except Exception:
            self._progress_pulsing = False
            self._progress_pulse_id = None

    def _stop_progress_pulse(self) -> None:
        if not self._progress_pulsing:
            return
        self._progress_pulsing = False
        aid = self._progress_pulse_id
        self._progress_pulse_id = None
        if aid is not None:
            try:
                self.after_cancel(aid)
            except Exception:
                pass
        try:
            self.progress.configure(progress_color=theme.PROGRESS_FILL)
        except Exception:
            pass

    # ------------------------------------------------------------ threads
    def _post(self, fn, *args, **kwargs) -> None:
        """Queue a callable to run on the Tk main thread (thread-safe)."""
        self._events.put((fn, args, kwargs))

    def _poll_events(self) -> None:
        if getattr(self, "_shutdown_done", False):
            return
        try:
            while True:
                fn, args, kwargs = self._events.get_nowait()
                try:
                    fn(*args, **kwargs)
                except Exception:
                    # Never let an event callback failure disappear silently:
                    # write it to logs/error.log so a stuck UI can be diagnosed.
                    try:
                        self._log_exception("event callback")
                    except Exception:
                        pass
        except queue.Empty:
            pass
        except Exception:
            pass
        if getattr(self, "_shutdown_done", False):
            return
        try:
            self._poll_after_id = self.after(25, self._poll_events)
        except Exception:
            self._poll_after_id = None

    def _log_exception(self, where: str) -> None:
        text = traceback.format_exc()
        try:
            os.makedirs(LOGS_DIR, exist_ok=True)
            with open(os.path.join(LOGS_DIR, "error.log"), "a", encoding="utf-8") as fh:
                fh.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} ({where}) =====\n{text}")
        except Exception:
            pass
        try:
            self._log(self._ui("[!] Внутренняя ошибка (%s): %s", where,
                               text.strip().splitlines()[-1][:200]))
        except Exception:
            pass

    def _on_tk_exception(self, exc_type, exc, tb) -> None:
        """Tk callback errors (button commands, after-callbacks, etc.)."""
        try:
            os.makedirs(LOGS_DIR, exist_ok=True)
            with open(os.path.join(LOGS_DIR, "error.log"), "a", encoding="utf-8") as fh:
                fh.write(
                    f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} (tk callback) =====\n"
                    + "".join(traceback.format_exception(exc_type, exc, tb))
                )
            self._log(self._ui("[!] Ошибка: %s", exc))
            self._set_status(self._ui("Ошибка: %s", exc), ERR, log=False)
        except Exception:
            pass

    def _get_engine(self) -> FaceSwapEngine:
        with self.engine_lock:
            if self.engine is None:
                self.engine = FaceSwapEngine(
                    det_size=640,
                    log=lambda m: self._post(self._log, m),
                    blend_mode="feather",
                    color_match=True,
                    enhancer=False,  # engine-level enhancer handled per job below
                )
            return self.engine

    def _get_colab(self):
        """Return the shared-T4 backend (one T4 for voice + face swap).

        Falls back to the legacy separate-session backend only if
        ``shared_backend`` is unavailable (e.g. voice module removed).
        """
        if self._colab is None:
            if SharedColabBackend is not None:
                try:
                    self._colab = SharedColabBackend(
                        log=lambda m: self._post(self._log, m),
                    )
                    return self._colab
                except Exception as exc:
                    self._post(self._log, f"Общий T4 недоступен ({exc}) — отдельная сессия faceswap")
            self._colab = ColabT4Backend(
                log=lambda m: self._post(self._log, m),
            )
        return self._colab

    def _is_shared_backend(self) -> bool:
        return SharedColabBackend is not None and isinstance(self._get_colab(), SharedColabBackend)

    def _probe_colab_async(self) -> None:
        def worker() -> None:
            try:
                st = self._get_colab().status()
                self._post(self._on_colab_status, st)
            except Exception as exc:
                self._post(self._on_colab_status, {"available": False, "reason": str(exc)})

        threading.Thread(target=worker, name="faceswap-colab-probe", daemon=True).start()

    def _on_colab_status(self, st: dict) -> None:
        # A late probe result must not overwrite the badge/hint while the user
        # has switched "Где считать" to local mode.
        self._colab_st = st
        if not self._use_colab():
            return
        if st.get("backend") == "shared":
            if st.get("available"):
                self.provider_badge.configure(
                    text=self._ui("Colab T4 общий · аккаунт %s", st.get("account")), text_color=OK
                )
                self.where_hint.configure(
                    text=self._ui("Общий Colab T4 (аккаунт %s) уже работает: голос RVC и "
                                  "замена лиц — на одной T4 и одном туннеле. Фото/видео считаются здесь.",
                                  st.get("account"))
                )
            elif st.get("rvc_ready") or st.get("tunnel"):
                self.provider_badge.configure(text=self._ui("Colab T4 общий · подключение"), text_color=WARN)
                self.where_hint.configure(
                    text=self._ui("T4 уже поднята (голос RVC работает). Сервис замены лиц подключится "
                                  "к ней при первом запуске — вторая T4 не создаётся.")
                )
            else:
                self.provider_badge.configure(text=self._ui("Colab T4 · локально"), text_color=MUTED)
                self.where_hint.configure(
                    text=self._ui("Общий T4 сейчас не запущен — при первом запуске он будет поднят "
                                  "автоматически (1–3 мин), и голос RVC сможет работать на нём же. "
                                  "Если T4 недоступна, переключите на «Локально».")
                )
            return
        if st.get("available"):
            self.provider_badge.configure(
                text=self._ui("Colab T4 · аккаунт %s", st.get("account")), text_color=OK
            )
            self.where_hint.configure(
                text=self._ui("Colab T4 активна (сессия «%s», аккаунт %s). "
                              "Фото/видео считаются на T4 и возвращаются на ПК.",
                              st.get("session"), st.get("account"))
            )
        else:
            self.provider_badge.configure(text=self._ui("Colab T4 · локально"), text_color=MUTED)
            self.where_hint.configure(
                text=self._ui("T4 сейчас не запущена — при первом запуске сессия «faceswap» будет создана "
                              "автоматически (1–3 мин). Если T4 недоступна, можно переключить на «Локально».")
            )

    # ------------------------------------------------------------ settings
    def _det_size(self) -> int:
        val = self.acc_seg.get() or ""
        return 320 if (val.startswith("Быстрее") or val.startswith("Faster")) else 640

    def _which(self) -> str:
        val = self.which_seg.get() or ""
        return "all" if val in ("Все лица", "All faces") else "largest"

    def _use_colab(self) -> bool:
        return self.where_seg.get().startswith("Colab")

    def _enhancer_on(self) -> bool:
        try:
            return bool(self.enh_switch.get())
        except Exception:
            return False

    # ------------------------------------------------------- DLC-look state
    def _mask_mode(self) -> str:
        try:
            value = self.mask_menu.get()
        except Exception:
            value = "DLC"
        low = (value or "").lower()
        if low.startswith("мягк") or low.startswith("soft"):
            return "feather"
        if low.startswith("мульт") or low.startswith("multi"):
            return "multiband"
        return "dlc"

    def _slider_num(self, slider, attr: str, fallback: float) -> float:
        try:
            return float(getattr(self, attr).cget("text").strip().rstrip("%").replace(",", "."))
        except Exception:
            pass
        try:
            return float(slider.get())
        except Exception:
            return fallback

    def _on_look_changed(self, _value=None) -> None:
        """Update the numeric labels next to the look sliders."""
        try:
            fh = float(self.forehead_slider.get())
            self.forehead_val.configure(text=self._ui("выкл") if fh < 1 else f"{fh:.0f}%")
            msize = float(self.mouth_slider.get())
            self.mouth_val.configure(text=f"{msize:.0f}")
            op = float(self.opacity_slider.get())
            self.opacity_val.configure(text=f"{op:.0f}%")
            sh = float(self.sharpness_slider.get()) / 10.0
            self.sharpness_val.configure(text=f"{sh:.1f}")
            iw = float(self.interp_slider.get()) / 100.0
            self.interp_val.configure(text=f"{iw:.2f}")
        except Exception:
            pass

    def _on_mouth_toggled(self) -> None:
        try:
            self.mouth_slider.configure(state="normal" if self.mouth_switch.get() else "disabled")
        except Exception:
            pass
        self._on_look_changed()

    def _look(self) -> LookOptions:
        """Current DLC-look settings (same options for local, webcam and shared T4)."""
        try:
            fh_pct = float(self.forehead_slider.get())
        except Exception:
            fh_pct = 0.0
        try:
            mouth = bool(self.mouth_switch.get())
        except Exception:
            mouth = False
        try:
            msize = float(self.mouth_slider.get()) if mouth else 0.0
        except Exception:
            msize = 100.0 if mouth else 0.0
        try:
            poisson = bool(self.poisson_switch.get())
        except Exception:
            poisson = False
        try:
            opacity = max(0.0, min(1.0, float(self.opacity_slider.get()) / 100.0))
        except Exception:
            opacity = 1.0
        try:
            sharpness = max(0.0, float(self.sharpness_slider.get()) / 10.0)
        except Exception:
            sharpness = 0.0
        try:
            color_match = bool(self.color_switch.get())
        except Exception:
            color_match = False
        try:
            interp = bool(self.interp_switch.get())
        except Exception:
            interp = False
        try:
            iw = max(0.01, min(0.99, float(self.interp_slider.get()) / 100.0))
        except Exception:
            iw = 0.20
        return LookOptions(
            mask_mode=self._mask_mode(),
            # slider 0 = off (off), 100 = keep the whole forehead (DLC: height=0)
            forehead_height=max(0.0, min(1.0, (100.0 - fh_pct) / 100.0)),
            mouth_mask=mouth,
            mouth_mask_size=msize,
            poisson_blend=poisson,
            opacity=opacity,
            sharpness=sharpness,
            color_match=color_match,
            enhance=False,   # GFPGAN is applied once by the engine/service
            interpolation=interp,
            interpolation_weight=iw,
        )

    def _on_accuracy_changed(self, value: str) -> None:
        self._log(f"Точность детекции: {value}")

    def _on_where_changed(self, value: str) -> None:
        self._where = "colab" if value.startswith("Colab") else "local"
        self._log(f"Где считать: {value}")
        # GFPGAN is cheap on T4 but slow on a small local GPU -> auto-pick a sane default.
        try:
            if self._where == "colab":
                self.enh_switch.select()
            else:
                self.enh_switch.deselect()
        except Exception:
            pass
        self._refresh_where_hint()
        if self._where == "colab":
            self._probe_colab_async()

    def _on_enhancer_changed(self) -> None:
        self._log(f"Улучшение лица (GFPGAN): {'вкл' if self._enhancer_on() else 'выкл'}")

    def _refresh_where_hint(self) -> None:
        if self._use_colab():
            self.where_hint.configure(
                text=self._ui("Colab T4 — ОБЩИЙ с голосовым ченджером: одна T4 и один туннель. "
                              "Фото/видео уходят на неё и возвращаются готовыми; если голос RVC уже "
                              "работает, вторая T4 не создаётся. Веб-камера всегда работает локально.")
            )
            self.provider_badge.configure(text="Colab T4")
        else:
            self.where_hint.configure(
                text=self._ui("Локально: %s на этом ПК. На небольшом GPU — медленнее; "
                              "GFPGAN локально включайте только для фото.", _provider_badge_text())
            )
            try:
                from engine import pick_providers, provider_label
                self.provider_badge.configure(text=provider_label(pick_providers()).split(" -> ")[0])
            except Exception:
                pass

    # ------------------------------------------------------------- source
    def _initial_dir(self) -> str:
        """Folder the file dialogs open in: last used, else Desktop, else samples."""
        try:
            if self._last_dir and os.path.isdir(self._last_dir):
                return self._last_dir
        except Exception:
            pass
        desk = os.path.join(os.path.expanduser("~"), "Desktop")
        if os.path.isdir(desk):
            return desk
        return SAMPLES_DIR if os.path.isdir(SAMPLES_DIR) else BASE_DIR

    def _remember_dir(self, path: str) -> None:
        try:
            d = os.path.dirname(os.path.abspath(path))
            if os.path.isdir(d):
                self._last_dir = d
        except Exception:
            pass

    def _on_pick_source(self) -> None:
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title=self._ui("Выберите фото с лицом"),
            initialdir=self._initial_dir(),
            filetypes=[(self._ui("Изображения"), "*.jpg *.jpeg *.jfif *.png *.webp *.bmp *.tif *.tiff"),
                       (self._ui("Все файлы"), "*.*")],
        )
        if path:
            self._remember_dir(path)
            self.load_source(path)

    def load_source(self, path: str) -> None:
        """Load a source image, detect faces, update preview and selector.

        Picking a second photo while the first one is still loading (the very
        first load compiles/loads the models and takes ~10–20 s) must never
        leave the app stuck on «Поиск лиц…».  The newest pick wins: the running
        worker's result is ignored and the pending photo is processed next.
        """
        preview = _load_preview(path, 330, 270)
        if preview is None:
            self._set_status(
                self._ui("Не удалось прочитать изображение: %s "
                         "(поддерживаются JPG, PNG, WEBP, BMP; HEIC/AVIF пересохраните в JPG)",
                         os.path.basename(path)),
                ERR,
            )
            self.source_status.configure(
                text=self._ui("Не удалось прочитать: %s", os.path.basename(path)), text_color=ERR
            )
            return
        self.source_path = path
        self.source_faces = []
        self.source_face_index = 0
        self._show_source_preview(preview, None)
        self.btn_source.configure(text=self._ui("Заменить фото лица…"))
        self.source_status.configure(text=self._ui("Поиск лиц…"), text_color=MUTED)
        self._set_status(self._ui("Загружаю фото: %s…", os.path.basename(path)), TEXT)

        if self._source_loading:
            # A worker is already running: remember the newest pick and let the
            # running worker finish; _on_source_loaded will start this one.
            self._source_pending = path
            self.source_status.configure(
                text=self._ui("Поиск лиц… (новое фото принято, обработаю следом)"), text_color=MUTED
            )
            return

        self._source_pending = None
        self._start_source_worker(path)

    def _start_source_worker(self, path: str) -> None:
        self._source_loading = True
        self._source_request_id += 1
        rid = self._source_request_id
        self.face_selector_frame.grid_remove()
        preview = _load_preview(path, 330, 270)

        def worker() -> None:
            try:
                engine = self._get_engine()
                _, faces = engine.detect_source_faces(path)
                self._post(self._on_source_loaded, rid, path, preview, faces, None)
            except Exception as exc:
                self._post(self._on_source_loaded, rid, path, preview, [], exc)

        threading.Thread(target=worker, name="faceswap-source", daemon=True).start()

    def _on_source_loaded(self, rid, path, preview, faces, error) -> None:
        # Ignore results of superseded loads (a newer photo was picked).
        if rid != self._source_request_id:
            return
        self._source_loading = False
        pending = self._source_pending
        self._source_pending = None

        if self.source_path == path:
            if error is not None:
                self.source_faces = []
                self.source_status.configure(text=self._ui("Ошибка: %s", error), text_color=ERR)
                self._set_status(self._ui("Ошибка загрузки фото-источника: %s", error), ERR)
            elif not faces:
                self.source_faces = []
                self.face_selector_frame.grid_remove()
                self.source_status.configure(
                    text=self._ui("Лицо не найдено. Попробуйте другое фото (анфас, крупнее)."),
                    text_color=ERR,
                )
                self._set_status(
                    self._ui("На фото-источнике не найдено лицо: %s. "
                             "Выберите фото, где лицо крупнее и не в профиль.", os.path.basename(path)),
                    WARN,
                )
            else:
                self.source_faces = list(faces or [])
                self.source_face_index = 0
                values = [
                    self._ui("Лицо %d (%s px², %.2f)", i + 1, f.area, f.score)
                    for i, f in enumerate(self.source_faces)
                ]
                self.face_selector.configure(values=values)
                self.face_selector.set(values[0])
                if len(self.source_faces) > 1:
                    self.face_selector_frame.grid()
                else:
                    self.face_selector_frame.grid_remove()
                self.source_status.configure(
                    text=self._ui("Найдено лиц: %d", len(self.source_faces)), text_color=OK
                )
                if preview is not None:
                    self._show_source_preview(preview, self.source_faces[0].bbox)
                self._set_status(
                    self._ui("Лицо-источник загружено: %s (лиц: %d)",
                             os.path.basename(path), len(self.source_faces)), OK
                )

        # Process the photo that was picked while this load was running.
        if pending and pending != path:
            self.source_path = pending
            self.source_faces = []
            self.source_face_index = 0
            self.source_status.configure(text=self._ui("Поиск лиц…"), text_color=MUTED)
            self._set_status(self._ui("Загружаю фото: %s…", os.path.basename(pending)), TEXT)
            self._start_source_worker(pending)

    def _show_source_preview(self, pil_img: Image.Image, bbox) -> None:
        try:
            img = pil_img.copy()
            if bbox is not None:
                from PIL import ImageDraw
                # bbox from full-res image -> preview coords via drawn scaled copy
                full = imread_unicode(self.source_path)
                if full is not None:
                    h, w = full.shape[:2]
                    pw, ph = img.size
                    sx, sy = pw / w, ph / h
                    draw = ImageDraw.Draw(img)
                    x1, y1, x2, y2 = [int(v) for v in bbox]
                    draw.rectangle(
                        [x1 * sx, y1 * sy, x2 * sx, y2 * sy],
                        outline="#ffffff", width=3,
                    )
            self._source_preview = ctk.CTkImage(
                light_image=img, dark_image=img, size=img.size
            )
            self.source_preview.configure(image=self._source_preview, text="")
        except Exception:
            pass

    def _on_face_selected(self, value: str) -> None:
        try:
            self.source_face_index = int(value.split()[1]) - 1
        except Exception:
            self.source_face_index = 0
        if self.source_faces:
            f = self.source_faces[self.source_face_index]
            preview = _load_preview(self.source_path, 330, 270)
            if preview is not None:
                self._show_source_preview(preview, f.bbox)
            self._log(self._ui("Выбрано лицо-источник: %s", value))

    # ---------------------------------------------------------- target photo
    def _on_pick_target_image(self) -> None:
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title=self._ui("Выберите целевое фото"),
            initialdir=self._initial_dir(),
            filetypes=[(self._ui("Изображения"), "*.jpg *.jpeg *.png *.webp *.bmp"),
                       (self._ui("Все файлы"), "*.*")],
        )
        if path:
            self._remember_dir(path)
            self.select_target_image(path)

    def select_target_image(self, path: str) -> None:
        preview = _load_preview(path, 620, 330)
        if preview is None:
            self._set_status(
                self._ui("Не удалось прочитать изображение: %s "
                         "(поддерживаются JPG, PNG, WEBP, BMP; HEIC/AVIF пересохраните в JPG)",
                         os.path.basename(path)),
                ERR,
            )
            return
        self.target_image_path = path
        self._photo_preview = ctk.CTkImage(
            light_image=preview, dark_image=preview, size=preview.size
        )
        self.photo_preview.configure(image=self._photo_preview, text="")
        self._set_status(
            self._ui("Целевое фото: %s — нажмите «Поменять лица»", os.path.basename(path)), TEXT
        )
        if self._processing:
            return
        if not self.source_faces:
            self._set_status(
                self._ui("Целевое фото: %s. Теперь загрузите фото лица-источника "
                         "слева (или выберите другое, если лицо не найдено).",
                         os.path.basename(path)), WARN,
            )

    # ---------------------------------------------------------- target video
    def _on_pick_target_video(self) -> None:
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title=self._ui("Выберите видео"),
            initialdir=self._initial_dir(),
            filetypes=[(self._ui("Видео"), "*.mp4 *.mov *.mkv *.avi *.webm *.m4v"),
                       (self._ui("Все файлы"), "*.*")],
        )
        if path:
            self._remember_dir(path)
            self.select_target_video(path)

    def select_target_video(self, path: str) -> None:
        if not os.path.isfile(path):
            self._set_status(self._ui("Видео не найдено"), ERR)
            return
        self.target_video_path = path
        engine = self._get_engine()
        info = engine._video_info(path)
        dur = _human_time(info["duration"]) if info["duration"] else "?"
        ru = ("Видео: %s\n%s×%s · %.1f fps · кадров: %d · длительность: %s"
              % (os.path.basename(path), info["width"], info["height"], info["fps"],
                 info["frames"], dur))
        text = self._ui("Видео: %s\n%s×%s · %.1f fps · кадров: %d · длительность: %s",
                        os.path.basename(path), info["width"], info["height"], info["fps"],
                        info["frames"], dur)
        self._videoinfo_args = (os.path.basename(path), info["width"], info["height"],
                                info["fps"], info["frames"], dur)
        self.video_info.configure(text=text)
        self.video_preview.configure(image=None, text=text)
        self._set_status(self._ui("Целевое видео: %s", os.path.basename(path)), TEXT)

    # -------------------------------------------------------------- workers
    def _set_busy(self, busy: bool) -> None:
        self._processing = busy
        state = "disabled" if busy else "normal"
        for b in (self.btn_swap_photo, self.btn_swap_video, self.btn_source):
            try:
                b.configure(state=state)
            except Exception:
                pass
        try:
            self.btn_cancel.configure(state="normal" if busy else "disabled")
        except Exception:
            pass

    def _on_cancel(self) -> None:
        self._cancel_event.set()
        if self._webcam_stop is not None:
            self._webcam_stop.set()
        self._set_status(self._ui("Отмена…"), WARN)

    def _check_ready(self) -> bool:
        if self._processing:
            self._set_status(self._ui("Дождитесь завершения текущей операции или нажмите «Отменить»."), WARN)
            return False
        if not self.source_path:
            self._set_status(self._ui("Сначала загрузите фото лица-источника."), WARN)
            return False
        if not self.source_faces:
            self._set_status(self._ui("На фото-источнике не найдено лицо — выберите другое фото."), WARN)
            return False
        return True

    def start_photo_swap(self) -> None:
        """Start photo swap in a background thread (safe to call from tests).

        Uses Colab T4 when «Где считать: Colab T4» is selected; otherwise the
        local engine (DirectML/CoreML/CUDA/CPU depending on the OS). Colab errors
        are reported in the status bar with a hint to switch to local mode.
        """
        if not self._check_ready():
            return
        if not self.target_image_path:
            self._set_status(self._ui("Выберите целевое фото."), WARN)
            return
        if self._processing:
            return
        self._cancel_event.clear()
        self._set_busy(True)
        self._set_progress(0.0, self._ui(
            "Запуск обработки фото на Colab T4…" if self._use_colab()
            else "Запуск обработки фото локально…"))
        src, dst = self.source_path, self.target_image_path
        face_idx = self.source_face_index
        det, which = self._det_size(), self._which()
        use_colab, enhancer = self._use_colab(), self._enhancer_on()
        look = self._look()

        def worker() -> None:
            try:
                ext = os.path.splitext(dst)[1].lower() or ".jpg"
                out = unique_path(OUTPUTS_DIR, timestamp_name("photo", ext))
                if use_colab:
                    backend = self._get_colab()
                    kw = dict(which=which, enhancer=enhancer, face_index=face_idx,
                              progress_cb=lambda p, m: self._post(self._set_progress, p, m),
                              cancel_event=self._cancel_event)
                    if SharedColabBackend is not None and isinstance(backend, SharedColabBackend):
                        kw["look"] = look
                    r = backend.swap_photo(src, dst, out, **kw)
                    if not r.get("ok"):
                        self._post(self._on_colab_failed, r, out, "photo")
                        return
                    res = SwapResult(
                        ok=True, output_path=out, faces_swapped=int(r.get("faces_swapped", 0) or 0),
                        elapsed_s=float(r.get("elapsed_s", 0.0)), providers=f"Colab T4 ({r.get('providers', '')})",
                        message=self._ui("Готово (Colab T4): заменено лиц — %d, %.1f с",
                                         int(r.get("faces_swapped", 0) or 0),
                                         float(r.get("elapsed_s", 0.0))),
                        meta={"backend": "colab"},
                    )
                else:
                    engine = self._get_engine()
                    engine.use_enhancer = enhancer
                    res = engine.swap_image(
                        src, dst, out, which=which, det_size=det,
                        face_index=face_idx,
                        progress_cb=lambda p, m: self._post(self._set_progress, p, m),
                        cancel_event=self._cancel_event,
                        look=look,
                    )
                self._post(self._on_photo_done, res)
            except Exception as exc:
                self._post(self._on_worker_error, exc)

        self._worker = threading.Thread(target=worker, name="faceswap-photo", daemon=True)
        self._worker.start()

    def _on_colab_failed(self, r: dict, out: str, kind: str) -> None:
        """Show a clear Colab error and offer the local fallback."""
        self._set_busy(False)
        self._set_progress(0.0)
        err = str(r.get("error", self._ui("неизвестная ошибка")))
        if r.get("cancelled"):
            self._set_status(self._ui("Отменено"), WARN)
            self._check_enable_webcam()
            return
        self._log(self._ui("Colab не смог обработать %s: %s", kind, err))
        self.where_hint.configure(
            text=self._ui("Colab T4 недоступна или вернула ошибку. Переключите «Где считать» на "
                          "«Локально» и повторите — локально работает без интернета и T4.")
        )
        self._set_status(
            self._ui("Colab T4 недоступна: %s — переключите «Где считать» на «Локально» "
                     "и повторите.", err[:160]), ERR,
        )
        self._check_enable_webcam()

    def _on_photo_done(self, res: SwapResult) -> None:
        self._last_result = res
        self._set_busy(False)
        msg = i18n.auto(res.message)
        if res.ok:
            self._last_output = res.output_path
            self._set_progress(1.0, msg)
            self._set_status(msg, OK)
            preview = _load_preview(res.output_path, 620, 330)
            if preview is not None:
                self._photo_preview = ctk.CTkImage(
                    light_image=preview, dark_image=preview, size=preview.size
                )
                self.photo_preview.configure(image=self._photo_preview, text="")
            self._log(self._ui("Результат: %s", res.output_path))
        else:
            self._set_progress(0.0)
            self._set_status(msg, ERR)
        self._check_enable_webcam()

    def start_video_swap(self) -> None:
        if not self._check_ready():
            return
        if not self.target_video_path:
            self._set_status(self._ui("Выберите видео."), WARN)
            return
        if self._processing:
            return
        self._cancel_event.clear()
        self._set_busy(True)
        self._set_progress(0.0, self._ui(
            "Запуск обработки видео на Colab T4…" if self._use_colab()
            else "Запуск обработки видео локально…"))
        src, dst = self.source_path, self.target_video_path
        face_idx = self.source_face_index
        det, which = self._det_size(), self._which()
        detect_every = 2
        use_colab, enhancer = self._use_colab(), self._enhancer_on()
        look = self._look()

        def worker() -> None:
            try:
                out = unique_path(OUTPUTS_DIR, timestamp_name("video", ".mp4"))
                if use_colab:
                    backend = self._get_colab()
                    kw = dict(which=which, enhancer=enhancer,
                              detect_every=detect_every, face_index=face_idx,
                              progress_cb=lambda p, m: self._post(self._set_progress, p, m),
                              cancel_event=self._cancel_event)
                    if SharedColabBackend is not None and isinstance(backend, SharedColabBackend):
                        kw["look"] = look
                    r = backend.swap_video(src, dst, out, **kw)
                    if not r.get("ok"):
                        self._post(self._on_colab_failed, r, out, "video")
                        return
                    res = SwapResult(
                        ok=True, output_path=out, frames=int(r.get("frames", 0) or 0),
                        elapsed_s=float(r.get("elapsed_s", 0.0)),
                        fps=float(r.get("fps", 0.0) or 0.0),
                        providers=f"Colab T4 ({r.get('providers', '')})",
                        message=f"Готово (Colab T4): {int(r.get('frames', 0) or 0)} кадров, "
                                f"{float(r.get('elapsed_s', 0.0)):.1f} с",
                        meta={"backend": "colab"},
                    )
                else:
                    engine = self._get_engine()
                    engine.use_enhancer = enhancer
                    res = engine.swap_video(
                        src, dst, out, which=which, det_size=det,
                        detect_every=detect_every, face_index=face_idx,
                        progress_cb=lambda p, m: self._post(self._set_progress, p, m),
                        cancel_event=self._cancel_event,
                        look=look,
                    )
                self._post(self._on_video_done, res)
            except Exception as exc:
                self._post(self._on_worker_error, exc)

        self._worker = threading.Thread(target=worker, name="faceswap-video", daemon=True)
        self._worker.start()

    def _on_video_done(self, res: SwapResult) -> None:
        self._last_result = res
        self._set_busy(False)
        msg = i18n.auto(res.message)
        if res.ok:
            self._last_output = res.output_path
            self._set_progress(1.0, msg)
            self._set_status(msg, OK)
            self._log(self._ui("Результат: %s", res.output_path))
        else:
            self._set_progress(0.0)
            self._set_status(msg, ERR)
        self._check_enable_webcam()

    def _on_worker_error(self, exc: Exception) -> None:
        self._set_busy(False)
        self._set_progress(0.0)
        self._set_status(self._ui("Ошибка: %s", exc), ERR)
        self._log(traceback.format_exc(limit=4))

    # -------------------------------------------------------------- webcam
    def _check_enable_webcam(self) -> None:
        try:
            self.btn_webcam.configure(
                state="normal",
                text=self._ui("Остановить камеру") if self._webcam_active else self._ui("Запустить камеру"),
            )
        except Exception:
            pass

    def _on_detect_cameras(self) -> None:
        self._set_status(self._ui("Поиск камер…"), TEXT)
        self._log(self._ui("Поиск доступных камер (может занять несколько секунд)…"))

        def worker() -> None:
            try:
                cams = list_cameras_detailed(8)
            except Exception:
                cams = []
            self._post(self._on_cameras_found, cams)

        threading.Thread(target=worker, name="faceswap-cams", daemon=True).start()

    def _on_cameras_found(self, cams: List[dict]) -> None:
        self._cameras_detail = cams
        phys = [c for c in cams if not c.get("is_virtual")]
        self._cameras = [int(c["index"]) for c in phys]
        if phys:
            values = [self._ui("Камера %d (%s)", c["index"], c["name"]) for c in phys]
            self.camera_menu.configure(values=values)
            self.camera_menu.set(values[0])
            self._set_status(self._ui("Найдено камер: %d (%s)", len(phys), ", ".join(values)), OK)
        else:
            virt = [c for c in cams if c.get("is_virtual")]
            if virt:
                values = [self._ui("Камера %d (%s) — источник-заглушка", c["index"], c["name"])
                          for c in virt]
                self.camera_menu.configure(values=values)
                self.camera_menu.set(values[0])
                self._set_status(
                    self._ui("Физическая камера не найдена. В списке — виртуальная камера: "
                             "она используется как источник-заглушка (в неё можно транслировать кадры "
                             "из OBS или тестового скрипта). Для реальной камеры подключите её и нажмите "
                             "«Найти камеры»."), WARN,
                )
            else:
                self.camera_menu.configure(values=[self._ui("Камера 0")])
                self.camera_menu.set(self._ui("Камера 0"))
                self._set_status(
                    self._ui("Камеры не найдены. Подключите камеру и нажмите «Найти камеры» ещё раз. "
                             "Можно продолжить работу с фото и видео."), WARN,
                )
        self._refresh_webcam_hint()

    def _on_webcam_output_changed(self, value: str) -> None:
        self._log(self._ui("Вывод камеры: %s", value))
        self._refresh_webcam_hint()

    def _refresh_webcam_hint(self) -> None:
        try:
            mode = self.webcam_output_seg.get()
        except Exception:
            mode = self._ui("Превью в окне")
        vname = virtual_camera_display_name()
        if mode.startswith("Виртуальная") or mode.startswith("Virtual"):
            ok, info = virtual_camera_available()
            if ok:
                self.webcam_hint.configure(
                    text=self._ui("Виртуальная камера готова (%s). В OBS / Discord / игре выберите "
                                  "камеру «%s». Превью в этом окне тоже показывается.", info, vname),
                    text_color=OK,
                )
            else:
                self.webcam_hint.configure(
                    text=self._ui("Виртуальная камера пока недоступна: %s Пока можно использовать «Превью в окне».", info),
                    text_color=WARN,
                )
        else:
            self.webcam_hint.configure(
                text=i18n.auto(virtual_camera_receiver_hint()),
                text_color=MUTED,
            )

    def _camera_index(self) -> int:
        """Parse the camera index from the menu label.

        Labels look like "Camera 0 (OBS Virtual Camera)" / "Камера 1 (USB Camera)";
        the index is the first integer after "Camera"/"Камера". Falls back to 0.
        """
        import re
        text = ""
        try:
            text = str(self.camera_menu.get())
        except Exception:
            pass
        m = re.search(r"(?:Камера|Camera)\s+(\d+)", text)
        if m:
            try:
                return int(m.group(1))
            except Exception:
                pass
        try:
            return int(text.strip())
        except Exception:
            return 0

    def _on_webcam_button(self) -> None:
        if self._webcam_active:
            self.stop_webcam()
        else:
            self.start_webcam()

    def start_webcam(self) -> None:
        if self._webcam_active:
            return
        if not self._check_ready():
            return
        if self._processing and self._worker is not None and self._worker.is_alive():
            self._set_status(self._ui("Дождитесь завершения обработки фото/видео."), WARN)
            return
        camera = self._camera_index()
        out_sel = self.webcam_output_seg.get() or ""
        output_mode = "obs" if (out_sel.startswith("Виртуальная") or out_sel.startswith("Virtual")) else "preview"
        # Webcam always runs locally: Colab would add ~1 s latency per frame.
        if self._use_colab():
            self._log(self._ui("Веб-камера работает только локально — Colab для камеры не используется."))
            self._set_status(
                self._ui("Для веб-камеры используется локальный GPU (Colab — только для фото/видео)."),
                WARN, log=False,
            )
        if output_mode == "obs":
            ok, info = virtual_camera_available()
            if not ok:
                self._set_status(i18n.auto(info), ERR)
                self.webcam_hint.configure(text=i18n.auto(info), text_color=ERR)
                return
        if not self._cameras and not self._cameras_detail:
            # Probe physical cameras once; if none, allow manual index (OBS VC can be
            # used as a fake source when no physical camera is attached).
            self._on_detect_cameras()
        self._webcam_stop = threading.Event()
        self._webcam_active = True
        self._set_busy_webcam(True)
        self._set_status(
            self._ui("Запуск камеры %d (%s)…", camera,
                     self._ui("виртуальная камера") if output_mode == "obs" else self._ui("превью")),
            TEXT)
        src, face_idx = self.source_path, self.source_face_index
        which = self._which()
        look = self._look()
        enhancer_webcam = self._enhancer_on()

        def worker() -> None:
            try:
                engine = self._get_engine()
                res = run_webcam_live(
                    engine, src, camera_index=camera, which=which,
                    det_size=320, face_index=face_idx,
                    output_mode=output_mode, show_window=False,
                    stop_event=self._webcam_stop,
                    frame_cb=self._webcam_frame_from_thread,
                    status_cb=lambda m: self._post(self._set_status, m, TEXT, False),
                    mirror=True, detect_every=5,
                    enhancer=enhancer_webcam, look=look,
                )
                self._post(self._on_webcam_done, res)
            except Exception as exc:
                self._post(self._on_webcam_done,
                           SwapResult(ok=False, message=self._ui("Ошибка камеры: %s", exc)))

        self._webcam_thread = threading.Thread(
            target=worker, name="faceswap-webcam", daemon=True
        )
        self._webcam_thread.start()
        self._poll_webcam()

    def _set_busy_webcam(self, active: bool) -> None:
        self._webcam_active = active
        try:
            self.btn_webcam.configure(
                text=self._ui("Остановить камеру") if active else self._ui("Запустить камеру"),
                fg_color=ERR if active else theme.PRIMARY_FILL,
                hover_color="#c96a6a" if active else theme.PRIMARY_HOVER,
                text_color=theme.BG if active else theme.PRIMARY_TEXT,
                border_color=ERR if active else theme.PRIMARY_FILL,
            )
        except Exception:
            pass
        for b in (self.btn_source, self.btn_swap_photo, self.btn_swap_video):
            try:
                b.configure(state="disabled" if active else "normal")
            except Exception:
                pass

    def _webcam_frame_from_thread(self, frame, fps: float) -> None:
        try:
            if self._webcam_queue.full():
                try:
                    self._webcam_queue.get_nowait()
                except queue.Empty:
                    pass
            self._webcam_queue.put_nowait((frame.copy(), fps))
        except Exception:
            pass

    def _poll_webcam(self) -> None:
        if not self._webcam_active or getattr(self, "_shutdown_done", False):
            self._webcam_after_id = None
            return
        try:
            frame, fps = self._webcam_queue.get_nowait()
            rgb = Image.fromarray(frame[:, :, ::-1])
            rgb = ImageOps.contain(rgb, (640, 360), Image.LANCZOS)
            self._webcam_image = ctk.CTkImage(
                light_image=rgb, dark_image=rgb, size=rgb.size
            )
            self.webcam_preview.configure(image=self._webcam_image, text="")
            out_sel = self.webcam_output_seg.get() or ""
            mode = (self._ui("виртуальная камера")
                    if (out_sel.startswith("Виртуальная") or out_sel.startswith("Virtual"))
                    else self._ui("превью"))
            self._status_var.set(self._ui("Камера: %.1f fps · вывод: %s · лицо обновляется ~2–4 раза/с",
                                          fps, mode))
            self._status_ru = "Камера: %.1f fps · вывод: %s · лицо обновляется ~2–4 раза/с"
            self._status_arg = (fps, mode)
        except queue.Empty:
            pass
        except Exception:
            pass
        try:
            self._webcam_after_id = self.after(33, self._poll_webcam)
        except Exception:
            self._webcam_after_id = None

    def stop_webcam(self) -> None:
        if self._webcam_stop is not None:
            self._webcam_stop.set()
        self._set_status(self._ui("Остановка камеры…"), WARN)

    def _on_webcam_done(self, res: SwapResult) -> None:
        self._webcam_active = False
        self._set_busy_webcam(False)
        msg = i18n.auto(res.message)
        if res.ok:
            self._set_status(msg, OK)
        else:
            low = (res.message or "").lower()
            self._set_status(msg, WARN if ("не найдена" in low or "not found" in low) else ERR)
        self._check_enable_webcam()

    # ------------------------------------------------------------ misc
    def _open_outputs(self) -> None:
        try:
            os.makedirs(OUTPUTS_DIR, exist_ok=True)
            import subprocess
            import sys as _sys
            if _sys.platform.startswith("win"):
                os.startfile(OUTPUTS_DIR)  # type: ignore[attr-defined]
            elif _sys.platform == "darwin":
                subprocess.Popen(["open", OUTPUTS_DIR])
            else:
                subprocess.Popen(["xdg-open", OUTPUTS_DIR])
            self._set_status(self._ui("Папка результатов: %s", OUTPUTS_DIR), TEXT, log=False)
        except Exception as exc:
            self._set_status(self._ui("Не удалось открыть папку: %s", exc), ERR)

    def _on_mode_changed(self, value: str) -> None:
        self._mode = {"Фото": "photo", "Видео": "video", "Веб-камера": "webcam",
                      "Photo": "photo", "Video": "video", "Webcam": "webcam"}.get(value, "photo")
        for name, frame in self._tab_frames.items():
            if name == value:
                frame.grid()
            else:
                frame.grid_remove()

    # -------------------------------------------------------------- shutdown
    def shutdown(self) -> None:
        """Stop timers/threads and close the tab's resources (called by the shell).

        Safe to call more than once and safe on a tab that never started any
        work. Stops the event/Webcam polling timers, cancels running jobs,
        signals the webcam thread and stops the worker threads gracefully.
        """
        if getattr(self, "_shutdown_done", False):
            return
        self._shutdown_done = True
        try:
            if getattr(self, "_lang_registered", False):
                i18n.off_change(self._on_lang_changed)
                self._lang_registered = False
        except Exception:
            pass
        try:
            self._cancel_event.set()
        except Exception:
            pass
        try:
            if self._webcam_stop is not None:
                self._webcam_stop.set()
        except Exception:
            pass
        # Cancel Tk timers (polling loops) so they stop rescheduling themselves.
        for attr in ("_poll_after_id", "_webcam_after_id", "_progress_anim_id",
                     "_progress_pulse_id"):
            try:
                aid = getattr(self, attr, None)
                if aid is not None:
                    self.after_cancel(aid)
            except Exception:
                pass
            try:
                setattr(self, attr, None)
            except Exception:
                pass
        self._progress_pulsing = False
        # Give worker threads a short chance to finish; they are daemons, so
        # shutdown never blocks the closing UI for long.
        for th in (self._worker, self._webcam_thread):
            try:
                if th is not None and th.is_alive():
                    th.join(timeout=2.0)
            except Exception:
                pass
        # Do not destroy widgets: the shell closes the window right after.
        # Just flush the log and disable pending callbacks.
        try:
            self._log(self._ui("Вкладка «Замена лиц» остановлена."))
        except Exception:
            pass

    def _on_close(self) -> None:
        """Standalone window close handler (used by faceswap_main.py)."""
        try:
            self.shutdown()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Точка входа для прямого запуска вкладки: python faceswap/fs_tab.py
# (обычно используется faceswap_main.py)
# ---------------------------------------------------------------------------
def main() -> None:
    import customtkinter as ctk

    theme.apply_ctk_theme()
    root = ctk.CTk(fg_color=BG)
    root.title(_t("VirtualLive · Замена лиц"))
    root.geometry("1220x820")
    root.minsize(1080, 740)
    try:
        ico = os.path.join(BASE_DIR, "faceswap.ico")
        if os.path.isfile(ico):
            root.iconbitmap(ico)
    except Exception:
        pass
    tab = FaceSwapTab(root)
    tab.pack(fill="both", expand=True)
    root.protocol("WM_DELETE_WINDOW", lambda: (tab.shutdown(), root.destroy()))
    root.mainloop()


if __name__ == "__main__":
    main()
