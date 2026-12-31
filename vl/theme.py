# -*- coding: utf-8 -*-
"""VirtualLive monochrome "iOS 26 liquid glass" design system.

Pure black canvas, near-black glass cards, 1px grey hairline borders and
white-on-black pill buttons.  No violet / cyan / blue accents: the accent is
simply white, while semantic states use desaturated mint / sand / soft red.

Tkinter (Tk 8.6) does not support alpha channels in colours, so the
"translucent glass" fills are pre-composited solid greys chosen to read as
white-at-8-20%-over-black (e.g. white 9% over #101010 -> #262626).

Import from the shell and tabs::

    from . import theme            # vl/*
    from vl import theme           # voice/* and faceswap/* (root is on sys.path)

Everything here is plain constants + tiny helpers; no Tk objects are created at
import time so the module is safe to import headless.
"""
from __future__ import annotations

import sys

# --------------------------------------------------------------------------- #
# Palette (monochrome, solid hex — Tk has no alpha)
# --------------------------------------------------------------------------- #
BG = "#000000"            # application canvas (pure black)
BG_SOFT = "#050505"       # page container
SIDE = "#070707"          # sidebar
CARD = "#101010"          # glass card base (near black)
CARD_2 = "#181818"        # inset / nested surface
CARD_3 = "#242424"        # hover / pressed inset
GLASS = "#131313"         # floating bar / control capsule
GLASS_HI = "#202020"      # highlighted glass (hover)
BORDER = "#262626"        # 1px hairline (~10% white over card)
BORDER_STRONG = "#404040"  # active / selected outlines (~19% white)
BORDER_SOFT = "#1b1b1b"
FG = "#ffffff"
FG_SOFT = "#e6e6e6"
DIM = "#a0a0a0"
DIM_2 = "#6e6e6e"
MUTED = "#8a8a8a"

# Button palette (glass pills)
BTN_FILL = "#1d1d1d"         # ~9% white over card
BTN_HOVER = "#303030"        # ~17% white over card
BTN_PRESS = "#141414"        # ~5% white
BTN_BORDER = "#3a3a3a"       # ~19% white outline
BTN_GHOST = "transparent"
BTN_GHOST_HOVER = "#1c1c1c"
PRIMARY_FILL = "#ffffff"     # primary action: white pill, black text
PRIMARY_HOVER = "#e4e4e4"
PRIMARY_PRESS = "#c9c9c9"
PRIMARY_TEXT = "#000000"

# Segmented controls
SEG_SELECTED = "#ffffff"
SEG_SELECTED_HOVER = "#e4e4e4"
SEG_SELECTED_TEXT = "#000000"
SEG_UNSELECTED = "#1b1b1b"
SEG_UNSELECTED_HOVER = "#2b2b2b"
SEG_TRACK = "#0c0c0c"        # capsule behind segmented buttons

# Inputs (combobox / entry / textbox)
INPUT_BG = "#191919"
INPUT_BORDER = "#343434"
INPUT_FOCUS = "#8a8a8a"
TEXTBOX_BG = "#0b0b0b"
TEXTBOX_FG = "#d6d6d6"
SCROLLBAR = "#303030"
SCROLLBAR_HOVER = "#4d4d4d"

# Semantic statuses (desaturated; monochrome look, readable state)
GOOD = "#b9f6c8"      # pale mint
OK = GOOD
WARN = "#ffd9a0"      # warm sand
BAD = "#ff9d9d"       # soft red
ERR = BAD
RUN = "#ffffff"
ACCENT = "#ffffff"
ACCENT_HOVER = "#e4e4e4"
VIOLET = "#ffffff"    # kept for API compatibility — no violet anymore
TEXT = FG

# Progress / animation
PROGRESS_TRACK = "#242424"
PROGRESS_FILL = "#c9c9c9"
PROGRESS_SHIMMER = "#ffffff"

# Backwards-compatible aliases (old modules imported BG/CARD/... names)
CARD2 = CARD_2

# --------------------------------------------------------------------------- #
# Typography
# --------------------------------------------------------------------------- #
UI_FONT = "Segoe UI"
if sys.platform == "darwin":
    UI_FONT = "SF Pro Text"
elif not sys.platform.startswith("win"):
    UI_FONT = "DejaVu Sans"

MONO_FONT = "Consolas"
if sys.platform == "darwin":
    MONO_FONT = "Menlo"
elif not sys.platform.startswith("win"):
    MONO_FONT = "DejaVu Sans Mono"

# Radii / sizes
RADIUS_CARD = 22
RADIUS_CARD_SM = 16
RADIUS_PILL = 999      # CTk clamps large radii to height/2
RADIUS_INPUT = 14
RADIUS_SEG = 16
BTN_HEIGHT = 36
BTN_HEIGHT_SM = 32
BTN_HEIGHT_LG = 44

_APPEARANCE_APPLIED = False


def font(size: int = 12, weight: str = "normal", mono: bool = False):
    """Return a CTkFont for the current platform (lazy import: headless-safe)."""
    import customtkinter as ctk  # noqa: PLC0415

    return ctk.CTkFont(family=MONO_FONT if mono else UI_FONT, size=size, weight=weight)


def apply_ctk_theme() -> None:
    """Force CustomTkinter into dark mode (we always draw our own colours).

    Idempotent: calling it twice does not re-theme CTk roots (which would reset
    the Windows titlebar icon).
    """
    global _APPEARANCE_APPLIED
    if _APPEARANCE_APPLIED:
        return
    try:
        import customtkinter as ctk  # noqa: PLC0415

        ctk.set_appearance_mode("dark")
        _APPEARANCE_APPLIED = True
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# Pill button style dicts
# --------------------------------------------------------------------------- #
def pill_kwargs(primary: bool = False, height: int = BTN_HEIGHT, **overrides) -> dict:
    """Keyword arguments for a glass pill CTkButton (radius = height/2)."""
    kw = dict(
        height=height,
        corner_radius=max(8, height // 2),
        border_width=1,
        fg_color=PRIMARY_FILL if primary else BTN_FILL,
        hover_color=PRIMARY_HOVER if primary else BTN_HOVER,
        border_color=PRIMARY_FILL if primary else BTN_BORDER,
        text_color=PRIMARY_TEXT if primary else FG,
        font=font(12, "bold"),
    )
    kw.update(overrides)
    return kw


def ghost_kwargs(height: int = BTN_HEIGHT, **overrides) -> dict:
    """Text-only pill (transparent fill) for nav rows / footer links."""
    kw = dict(
        height=height,
        corner_radius=max(8, height // 2),
        border_width=0,
        fg_color="transparent",
        hover_color=BTN_GHOST_HOVER,
        text_color=FG,
        font=font(12),
    )
    kw.update(overrides)
    return kw


def card_kwargs(**overrides) -> dict:
    """Keyword arguments for a rounded glass card."""
    kw = dict(fg_color=CARD, corner_radius=RADIUS_CARD, border_width=1, border_color=BORDER)
    kw.update(overrides)
    return kw


def seg_kwargs(height: int = 34, **overrides) -> dict:
    """Keyword arguments for a monochrome pill segmented control.

    Selected segment = white pill with black label; unselected segments = dark
    glass with white label (the per-state label colours are handled by
    ``vl.widgets.GlassSegmentedButton``).
    """
    kw = dict(
        height=height,
        corner_radius=max(8, height // 2),
        selected_color=SEG_SELECTED,
        selected_hover_color=SEG_SELECTED_HOVER,
        unselected_color=SEG_UNSELECTED,
        unselected_hover_color=SEG_UNSELECTED_HOVER,
        text_color=FG,
        text_color_disabled=DIM,
    )
    kw.update(overrides)
    return kw


def input_kwargs(**overrides) -> dict:
    """Keyword arguments for combobox / entry style inputs."""
    kw = dict(
        fg_color=INPUT_BG,
        border_color=INPUT_BORDER,
        border_width=1,
        button_color=INPUT_BG,
        button_hover_color=CARD_3,
        text_color=FG,
        dropdown_fg_color=CARD_2,
        dropdown_hover_color=CARD_3,
        dropdown_text_color=FG,
        corner_radius=RADIUS_INPUT,
    )
    kw.update(overrides)
    return kw


def menu_kwargs(**overrides) -> dict:
    """Keyword arguments for CTkOptionMenu (no border_color/border_width: unsupported)."""
    kw = dict(
        fg_color=INPUT_BG,
        button_color=INPUT_BG,
        button_hover_color=CARD_3,
        text_color=FG,
        dropdown_fg_color=CARD_2,
        dropdown_hover_color=CARD_3,
        dropdown_text_color=FG,
        corner_radius=RADIUS_INPUT,
    )
    kw.update(overrides)
    return kw


def switch_kwargs(**overrides) -> dict:
    """Keyword arguments for monochrome switches."""
    kw = dict(
        progress_color="#d9d9d9",
        button_color=FG,
        button_hover_color="#e4e4e4",
        fg_color=CARD_3,
        text_color=FG,
    )
    kw.update(overrides)
    return kw


def slider_kwargs(**overrides) -> dict:
    """Keyword arguments for monochrome sliders."""
    kw = dict(
        fg_color=CARD_3,
        progress_color="#e8e8e8",
        button_color=FG,
        button_hover_color="#d0d0d0",
        height=18,
    )
    kw.update(overrides)
    return kw


# --------------------------------------------------------------------------- #
# Animation helpers (pure, Tk-independent — unit-testable headless)
# --------------------------------------------------------------------------- #
def ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, float(t)))
    return 1.0 - (1.0 - t) ** 3


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * max(0.0, min(1.0, float(t)))


def hex_to_rgb(color: str) -> tuple[int, int, int]:
    """'#rrggbb' or '#rrggbbaa' -> (r, g, b); falls back to black."""
    try:
        c = str(color).strip().lstrip("#")
        if len(c) == 8:
            c = c[:6]
        if len(c) == 3:
            c = "".join(ch * 2 for ch in c)
        if len(c) != 6:
            return (0, 0, 0)
        return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))
    except Exception:  # noqa: BLE001
        return (0, 0, 0)


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    r, g, b = (max(0, min(255, int(v))) for v in rgb)
    return "#%02x%02x%02x" % (r, g, b)


def mix(c1: str, c2: str, t: float) -> str:
    """Blend two hex colours (t=0 -> c1, t=1 -> c2). Non-hex falls back to c2."""
    try:
        a = hex_to_rgb(c1)
        b = hex_to_rgb(c2)
    except Exception:  # noqa: BLE001
        return c2
    t = max(0.0, min(1.0, float(t)))
    return rgb_to_hex((round(lerp(a[0], b[0], t)), round(lerp(a[1], b[1], t)), round(lerp(a[2], b[2], t))))


def format_eta(seconds, lang: str = "en") -> str:
    """Human 'time remaining' fragment, e.g. '~2 min' / '~2 мин'.

    Returns '' when the estimate is unknown (seconds is None / NaN / < 0).
    The caller prefixes it ("left" / "осталось") as needed.
    """
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return ""
    if s != s or s < 0:  # NaN or unknown
        return ""
    ru = str(lang).lower().startswith("ru")
    if s < 5:
        return "меньше 5 с" if ru else "under 5 s"
    if s < 60:
        sec = int(round(s))
        return ("~%d с" % sec) if ru else ("~%d s" % sec)
    mins = int(round(s / 60.0))
    if mins < 60:
        return ("~%d мин" % mins) if ru else ("~%d min" % mins)
    h, m = divmod(mins, 60)
    if ru:
        return ("~%d ч %d мин" % (h, m)) if m else ("~%d ч" % h)
    return ("~%d h %d min" % (h, m)) if m else ("~%d h" % h)


def format_rate(bytes_per_sec, lang: str = "en") -> str:
    """Human download speed, e.g. '12.4 MB/s' / '12,4 МБ/с'."""
    try:
        v = float(bytes_per_sec)
    except (TypeError, ValueError):
        return ""
    if v != v or v <= 0:
        return ""
    units = ("B", "KB", "MB", "GB") if not str(lang).lower().startswith("ru") else ("Б", "КБ", "МБ", "ГБ")
    i = 0
    while v >= 1024.0 and i < len(units) - 1:
        v /= 1024.0
        i += 1
    suffix = "/s" if not str(lang).lower().startswith("ru") else "/с"
    return ("%.1f %s%s" % (v, units[i], suffix)) if i else ("%.0f %s%s" % (v, units[i], suffix))


def format_size(n, lang: str = "en") -> str:
    """Human file size, e.g. '280 MB' / '280 МБ' ('' for unknown)."""
    try:
        v = float(n)
    except (TypeError, ValueError):
        return ""
    if v != v or v < 0:
        return ""
    ru = str(lang).lower().startswith("ru")
    units = ("B", "KB", "MB", "GB", "TB") if not ru else ("Б", "КБ", "МБ", "ГБ", "ТБ")
    i = 0
    while v >= 1024.0 and i < len(units) - 1:
        v /= 1024.0
        i += 1
    if i == 0:
        return "%d %s" % (int(v), units[i])
    return ("%.1f %s" % (v, units[i])).replace(".0 ", " ")


def mono_image(pil_img):
    """Convert a PIL image to monochrome, preserving alpha (for the B&W UI).

    Used for the brand icons embedded in the shell / voice / face-swap
    headers so the interface stays strictly black & white.
    """
    try:
        from PIL import ImageOps
        if pil_img.mode in ("RGBA", "LA") or "transparency" in pil_img.info:
            rgba = pil_img.convert("RGBA")
            r, g, b, a = rgba.split()
            grey = ImageOps.grayscale(rgba)
            out = grey.convert("RGB")
            out.putalpha(a)
            return out
        return ImageOps.grayscale(pil_img.convert("RGB")).convert("RGB")
    except Exception:  # noqa: BLE001
        return pil_img


# Legacy name used by some callers (FONT = font family string)
FONT = UI_FONT

__all__ = [
    "BG", "BG_SOFT", "SIDE", "CARD", "CARD_2", "CARD_3", "GLASS", "GLASS_HI",
    "BORDER", "BORDER_STRONG", "BORDER_SOFT", "FG", "FG_SOFT", "DIM", "DIM_2", "MUTED",
    "BTN_FILL", "BTN_HOVER", "BTN_PRESS", "BTN_BORDER", "BTN_GHOST", "BTN_GHOST_HOVER",
    "PRIMARY_FILL", "PRIMARY_HOVER", "PRIMARY_PRESS", "PRIMARY_TEXT",
    "SEG_SELECTED", "SEG_SELECTED_HOVER", "SEG_SELECTED_TEXT", "SEG_UNSELECTED",
    "SEG_UNSELECTED_HOVER", "SEG_TRACK", "INPUT_BG", "INPUT_BORDER", "INPUT_FOCUS",
    "TEXTBOX_BG", "TEXTBOX_FG", "SCROLLBAR", "SCROLLBAR_HOVER",
    "GOOD", "OK", "WARN", "BAD", "ERR", "RUN", "ACCENT", "ACCENT_HOVER", "VIOLET", "TEXT",
    "PROGRESS_TRACK", "PROGRESS_FILL", "PROGRESS_SHIMMER",
    "UI_FONT", "MONO_FONT", "FONT", "RADIUS_CARD", "RADIUS_CARD_SM", "RADIUS_PILL",
    "RADIUS_INPUT", "RADIUS_SEG", "BTN_HEIGHT", "BTN_HEIGHT_SM", "BTN_HEIGHT_LG",
    "font", "apply_ctk_theme", "pill_kwargs", "ghost_kwargs", "card_kwargs",
    "seg_kwargs", "input_kwargs", "switch_kwargs", "slider_kwargs",
    "ease_out_cubic", "lerp", "hex_to_rgb", "rgb_to_hex", "mix",
    "format_eta", "format_rate", "format_size", "mono_image",
]
