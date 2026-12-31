# -*- coding: utf-8 -*-
"""Small animated widgets / helpers for the VirtualLive glass UI.

Only CustomTkinter + theme constants; every timer is guarded so headless smoke
tests (``root.withdraw()``, no mainloop) and ``shutdown()`` never leave stray
callbacks.  Kept in a separate module so ``vl.theme`` stays Tk-free.
"""
from __future__ import annotations

import time

import customtkinter as ctk

from . import theme


def _alive(widget) -> bool:
    try:
        return bool(widget.winfo_exists())
    except Exception:  # noqa: BLE001
        return False


def _cancel(widget, attr: str) -> None:
    aid = getattr(widget, attr, None)
    if aid is not None:
        try:
            widget.after_cancel(aid)
        except Exception:  # noqa: BLE001
            pass
    setattr(widget, attr, None)


class PillButton(ctk.CTkButton):
    """Glass pill button with a smooth colour transition on hover/press.

    CTk's built-in hover snaps between two solid colours; this subclass
    interpolates ``fg_color`` over ~140 ms (6 steps) on <Enter>/<Leave>.
    The default ``hover_color`` is used as the animation target, so the
    plain CTk behaviour degrades gracefully if the animation cannot run.
    """

    def __init__(self, master=None, *, animate: bool = True, **kwargs):
        self._anim_id = None
        self._anim_base = kwargs.get("fg_color", theme.BTN_FILL)
        self._anim_target = self._anim_base
        self._anim_cur = self._anim_base
        self._hovering = False
        super().__init__(master, **kwargs)
        self._animate = animate
        if animate:
            try:
                self.bind("<Enter>", self._anim_enter, add="+")
                self.bind("<Leave>", self._anim_leave, add="+")
            except Exception:  # noqa: BLE001
                self._animate = False

    # -- animation ---------------------------------------------------------
    def _anim_enter(self, _event=None):
        self._hovering = True
        self._animate_to(self.cget("hover_color"))

    def _anim_leave(self, _event=None):
        self._hovering = False
        self._animate_to(self._anim_base)

    def _animate_to(self, target) -> None:
        if not self._animate or not _alive(self):
            return
        if not isinstance(target, str) or target == "transparent":
            return
        base = self._anim_base if isinstance(self._anim_base, str) else target
        if not isinstance(base, str) or base == "transparent":
            # transparent buttons just use CTk's own hover handling
            return
        _cancel(self, "_anim_id")
        self._anim_target = target
        try:
            start = self.cget("fg_color")
            self._anim_cur = start if isinstance(start, str) and start.startswith("#") else base
        except Exception:  # noqa: BLE001
            self._anim_cur = base
        steps = 6
        self._anim_step(base, target, 1, steps)

    def _anim_step(self, base: str, target: str, i: int, steps: int) -> None:
        if not _alive(self):
            self._anim_id = None
            return
        t = i / float(steps)
        col = theme.mix(base, target, theme.ease_out_cubic(t))
        try:
            self.configure(fg_color=col)
        except Exception:  # noqa: BLE001
            self._anim_id = None
            return
        if i < steps:
            try:
                self._anim_id = self.after(22, lambda: self._anim_step(base, target, i + 1, steps))
            except Exception:  # noqa: BLE001
                self._anim_id = None
        else:
            self._anim_id = None

    def set_base_color(self, color: str, hover: str | None = None) -> None:
        """Change the resting colour (e.g. Stop button turning into Start)."""
        self._anim_base = color
        try:
            self.configure(fg_color=color)
            if hover is not None:
                self.configure(hover_color=hover)
        except Exception:  # noqa: BLE001
            pass

    def destroy(self):
        _cancel(self, "_anim_id")
        super().destroy()


class GlassProgressBar(ctk.CTkProgressBar):
    """Progress bar with smooth interpolation, pulse/shimmer while busy.

    ``set(value, animate=True)`` eases toward *value* instead of snapping.
    ``start_pulse()`` / ``stop_pulse()`` drive a subtle brightness shimmer and
    an indeterminate sweep when the total size is unknown.
    """

    def __init__(self, master=None, *, height: int = 10, **kwargs):
        kwargs.setdefault("fg_color", theme.PROGRESS_TRACK)
        kwargs.setdefault("progress_color", theme.PROGRESS_FILL)
        kwargs.setdefault("corner_radius", max(4, height // 2))
        kwargs.setdefault("border_width", 0)
        super().__init__(master, height=height, **kwargs)
        self._target = 0.0
        self._shown = 0.0
        self._anim_id = None
        self._pulse_id = None
        self._pulse_on = False
        self._pulse_phase = 0.0
        self._indeterminate = False

    # -- smooth value ------------------------------------------------------
    def set(self, value, animate: bool = True):
        try:
            v = max(0.0, min(1.0, float(value)))
        except Exception:  # noqa: BLE001
            v = 0.0
        if not animate or not _alive(self):
            self._target = self._shown = v
            _cancel(self, "_anim_id")
            return super().set(v)
        self._target = v
        if self._anim_id is None:
            self._animate_step()

    def _animate_step(self) -> None:
        self._anim_id = None
        if not _alive(self):
            return
        diff = self._target - self._shown
        if abs(diff) < 0.004:
            self._shown = self._target
            try:
                super().set(self._shown)
            except Exception:  # noqa: BLE001
                pass
            return
        self._shown += diff * 0.28
        try:
            super().set(self._shown)
            self._anim_id = self.after(28, self._animate_step)
        except Exception:  # noqa: BLE001
            self._anim_id = None

    def snap(self, value: float) -> None:
        self.set(value, animate=False)

    # -- shimmer / pulse ---------------------------------------------------
    def start_pulse(self, indeterminate: bool = False) -> None:
        """Shimmer the fill (and sweep when the total size is unknown)."""
        if not _alive(self):
            return
        if self._pulse_on and self._indeterminate == indeterminate:
            return
        self._pulse_on = True
        self._indeterminate = bool(indeterminate)
        if indeterminate:
            try:
                self.configure(mode="indeterminate")
                self.start()
            except Exception:  # noqa: BLE001
                pass
        else:
            try:
                if self.cget("mode") != "determinate":
                    self.stop()
                    self.configure(mode="determinate")
            except Exception:  # noqa: BLE001
                pass
        self._pulse_phase = 0.0
        if self._pulse_id is None:
            self._pulse_tick()

    def stop_pulse(self, value: float | None = None) -> None:
        self._pulse_on = False
        _cancel(self, "_pulse_id")
        try:
            if self._indeterminate:
                self.stop()
                self.configure(mode="determinate")
        except Exception:  # noqa: BLE001
            pass
        self._indeterminate = False
        try:
            self.configure(progress_color=theme.PROGRESS_FILL)
        except Exception:  # noqa: BLE001
            pass
        if value is not None:
            self.set(value)
        else:
            # snap the little bit of eased value left after an indeterminate run
            try:
                super().set(self._target)
                self._shown = self._target
            except Exception:  # noqa: BLE001
                pass

    def _pulse_tick(self) -> None:
        self._pulse_id = None
        if not self._pulse_on or not _alive(self):
            return
        if not self._indeterminate:
            self._pulse_phase += 0.22
            # brightness wave between soft grey and white
            k = 0.5 + 0.5 * __import__("math").sin(self._pulse_phase)
            col = theme.mix(theme.PROGRESS_FILL, "#ffffff", 0.35 + 0.65 * k)
            try:
                self.configure(progress_color=col)
            except Exception:  # noqa: BLE001
                self._pulse_on = False
                return
        try:
            self._pulse_id = self.after(70, self._pulse_tick)
        except Exception:  # noqa: BLE001
            self._pulse_id = None

    def destroy(self):
        _cancel(self, "_anim_id")
        _cancel(self, "_pulse_id")
        try:
            self.stop()
        except Exception:  # noqa: BLE001
            pass
        super().destroy()


class GlassSegmentedButton(ctk.CTkSegmentedButton):
    """iOS-style pill segmented control with per-state text colour.

    CustomTkinter's segmented button uses one ``text_color`` for both the
    selected and unselected segments; with a white selected pill that makes the
    selected label invisible (or the unselected ones unreadable).  This
    subclass recolours the selected segment's label to black and the rest to
    the regular foreground colour whenever the selection changes, and eases the
    segment fill on hover via CTk's own hover colour.

    Usage::

        GlassSegmentedButton(parent, values=["EN", "РУ"], command=cb,
                             **theme.seg_kwargs(height=36, corner_radius=18))
    """

    def __init__(self, master=None, **kwargs):
        super().__init__(master, **kwargs)
        self._sync_segment_colors()

    def _sync_segment_colors(self) -> None:
        try:
            cur = self.get()
        except Exception:  # noqa: BLE001
            return
        for value, btn in list(getattr(self, "_buttons_dict", {}).items()):
            try:
                btn.configure(text_color=(theme.PRIMARY_TEXT if value == cur else theme.FG))
            except Exception:  # noqa: BLE001
                pass

    def _select_button_by_value(self, value: str):
        super()._select_button_by_value(value)
        self._sync_segment_colors()

    def set(self, value: str, from_variable_callback: bool = False,
            from_button_callback: bool = False):
        super().set(value, from_variable_callback, from_button_callback)
        self._sync_segment_colors()

    def configure(self, **kwargs):
        super().configure(**kwargs)
        if "values" in kwargs or "selected_color" in kwargs or "text_color" in kwargs:
            self._sync_segment_colors()


class Spinner:
    """Tiny text spinner attached to a CTkLabel (e.g. 'checking environment').

    ``stop()`` restores the given final text; safe if the label is destroyed.
    """

    FRAMES = ("◐", "◓", "◑", "◒")

    def __init__(self, label, text_fn=None, interval: int = 120):
        self.label = label
        self.text_fn = text_fn or (lambda i: "◐")
        self.interval = interval
        self._id = None
        self._i = 0
        self._running = False

    def start(self) -> None:
        if not _alive(self.label):
            return
        self._running = True
        if self._id is None:
            self._tick()

    def stop(self) -> None:
        self._running = False
        self._id = None
        _cancel(self, "_id")

    def _tick(self) -> None:
        self._id = None
        if not self._running or not _alive(self.label):
            return
        try:
            self.label.configure(text=self.text_fn(self._i))
        except Exception:  # noqa: BLE001
            self._running = False
            return
        self._i += 1
        try:
            self._id = self.label.after(self.interval, self._tick)
        except Exception:  # noqa: BLE001
            self._id = None


def slide_in(widget, *, axis: str = "x", from_px: int = 18, steps: int = 6, interval: int = 18,
             base_padx: int = 0, base_pady: int = 0) -> None:
    """Cheap tab-reveal animation: slide the grid padding from *from_px* to 0.

    Guards destroyed widgets; no-op when the widget is not managed by grid.
    """
    if not _alive(widget):
        return
    try:
        info = widget.grid_info()
    except Exception:  # noqa: BLE001
        return
    if not info:
        return
    state = {"i": 0, "id": None}

    def step():
        state["id"] = None
        if not _alive(widget):
            return
        state["i"] += 1
        t = theme.ease_out_cubic(state["i"] / float(steps))
        off = int(round(from_px * (1.0 - t)))
        try:
            if axis == "x":
                widget.grid_configure(padx=(base_padx + off, base_padx))
            else:
                widget.grid_configure(pady=(base_pady + off, base_pady))
        except Exception:  # noqa: BLE001
            return
        if state["i"] < steps:
            try:
                state["id"] = widget.after(interval, step)
            except Exception:  # noqa: BLE001
                state["id"] = None

    step()


class RollingNumber:
    """Animated integer counter for labels ('42%' -> '58%' smoothly).

    Optional helper; formatting is delegated to *fmt*.
    """

    def __init__(self, label, fmt="%d%%", interval: int = 40):
        self.label = label
        self.fmt = fmt
        self.interval = interval
        self._cur = 0.0
        self._target = 0.0
        self._id = None
        self._running = False

    def set(self, value: float) -> None:
        self._target = float(value)
        if not self._running:
            self._running = True
            self._tick()

    def _tick(self) -> None:
        self._id = None
        if not _alive(self.label):
            self._running = False
            return
        diff = self._target - self._cur
        if abs(diff) < 0.6:
            self._cur = self._target
            self._running = False
        else:
            self._cur += diff * 0.3
        try:
            self.label.configure(text=self.fmt % round(self._cur))
        except Exception:  # noqa: BLE001
            self._running = False
            return
        if self._running:
            try:
                self._id = self.label.after(self.interval, self._tick)
            except Exception:  # noqa: BLE001
                self._running = False


def now() -> float:
    return time.monotonic()


__all__ = ["PillButton", "GlassProgressBar", "GlassSegmentedButton", "Spinner",
           "slide_in", "RollingNumber", "now"]
