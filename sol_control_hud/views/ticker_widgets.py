"""Small Tk pieces the ticker draws with: the colored segment label, the tooltip, text and color helpers.
Split out of ticker.py on 2026-10-08 (moved verbatim); ticker.py re-exports every name."""
from __future__ import annotations

import tkinter as tk
from collections import OrderedDict
from tkinter import font as tkfont
from .ticker_base import BG_CARD, BORDER_COLOR, TEXT_MAIN
from .ticker_win import get_screen_and_work_area
from ..swallow import note as _swallowed


_WIDTH_CACHE: OrderedDict = OrderedDict()
_WIDTH_CACHE_MAX = 2048


def font_key(font) -> tuple:
    """What a font actually is right now (family, size, weight...): one Tcl call. Fonts are changed in place
    (font.configure(size=...)), so widths are keyed on this, never on the font object or its name."""
    return tuple(sorted(font.actual().items()))


def measure(font, text: str, key: tuple | None = None) -> int:
    """font.measure(text) through a bounded cache. Pass `key` (font_key(font)) when measuring many strings in a row."""
    if key is None:
        key = font_key(font)
    ck = (key, text)
    w = _WIDTH_CACHE.get(ck)
    if w is None:
        w = font.measure(text)
        _WIDTH_CACHE[ck] = w
        if len(_WIDTH_CACHE) > _WIDTH_CACHE_MAX:
            _WIDTH_CACHE.popitem(last=False)
    else:
        _WIDTH_CACHE.move_to_end(ck)
    return w


def fit_prefix(font, text: str, room: int, key: tuple | None = None) -> str:
    """The longest prefix of text that measures <= room pixels (binary search)."""
    if key is None:
        key = font_key(font)
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if measure(font, text[:mid], key) <= room:
            low = mid
        else:
            high = mid - 1
    return text[:low]


def truncate_text(text: str, font: tkfont.Font, max_pixels: int) -> str:
    """Truncates text with an ellipsis ('…') so it fits within max_pixels."""
    key = font_key(font)
    if measure(font, text, key) <= max_pixels:
        return text
    ellipsis = "…"
    ellipsis_w = measure(font, ellipsis, key)
    avail = max_pixels - ellipsis_w
    if avail <= 0:
        return ellipsis
    return fit_prefix(font, text, avail, key) + ellipsis


def interpolate_color(color_a: str, color_b: str, factor: float) -> str:
    """Interpolate between color_a (factor=0.0) and color_b (factor=1.0) in RGB space."""
    factor = max(0.0, min(1.0, factor))
    try:
        r1, g1, b1 = int(color_a[1:3], 16), int(color_a[3:5], 16), int(color_a[5:7], 16)
        r2, g2, b2 = int(color_b[1:3], 16), int(color_b[3:5], 16), int(color_b[5:7], 16)
        r = int(r1 + (r2 - r1) * factor)
        g = int(g1 + (g2 - g1) * factor)
        b = int(b1 + (b2 - b1) * factor)
        return f"#{r:02x}{g:02x}{b:02x}"
    except Exception:
        return color_b


class SegmentLabel(tk.Canvas):
    """A one-line label whose parts have their own colors (red = worse, green = better, ...: see ticker_data).
    Takes the Label calls the rest of the code uses (configure(text=, fg=, bg=), cget('fg'/'text')) and adds
    set_segments([(text, color), ...]). Too-long text ends in '…' like truncate_text."""

    def __init__(self, master, font: tkfont.Font, bg: str, fg: str, max_px: int = 0, **kw):
        super().__init__(master, bg=bg, highlightthickness=0, bd=0, height=font.metrics("linespace") + 2, **kw)
        self._font, self._fg, self._segments, self.max_px = font, fg, [], max_px
        self._offset_x = 0
        self._anim_timer = None
        self._marquee_mode = False
        self._marquee_x = 0.0
        self._marquee_width = 0.0
        self._marquee_spans: list[tuple[str, float, float]] = []
        self.bind("<Configure>", lambda e: self._redraw())

    def configure(self, cnf=None, **kw):
        if "text" in kw:
            self._segments = [(str(kw.pop("text")), None)]
        if "fg" in kw:
            self._fg = kw.pop("fg")
        if "font" in kw:
            self._font = kw.pop("font")
        if cnf or kw:
            super().configure(cnf, **kw)
        if not self._marquee_mode:
            self._redraw()

    config = configure

    def cget(self, key):
        if key == "fg":
            return self._fg
        if key == "text":
            return "".join(t for t, _ in self._segments)
        return super().cget(key)

    def set_segments(self, segments: list[tuple[str, str | None]], max_px: int | None = None, animate: bool = False) -> None:
        self._marquee_mode = False
        self._marquee_spans = []
        self._segments = list(segments)
        if max_px is not None:
            self.max_px = max_px
        if animate:
            self.animate_slide_in()
        else:
            if self._anim_timer is not None:
                try:
                    self.after_cancel(self._anim_timer)
                except Exception:
                    _swallowed("ticker_widgets.SegmentLabel.set_segments")
                self._anim_timer = None
            self._offset_x = 0
            self._redraw()

    def animate_slide_in(self) -> None:
        if self._anim_timer is not None:
            try:
                self.after_cancel(self._anim_timer)
            except Exception:
                _swallowed("ticker_widgets.SegmentLabel.animate_slide_in")
            self._anim_timer = None

        offsets = [14, 7, 2, 0]
        step = 0

        def _step():
            nonlocal step
            if step < len(offsets):
                if step == 0:                          # lay out once, then just slide the items
                    self._offset_x = 0
                    self._redraw()
                target = offsets[step]
                step += 1
                dx = target - self._offset_x
                self._offset_x = target                # a <Configure> redraw mid-slide starts from here
                if dx:
                    self.move("all", dx, 0)
                if step < len(offsets):
                    self._anim_timer = self.after(22, _step)
                else:
                    self._anim_timer = None
        _step()

    def _redraw(self) -> None:
        if self._marquee_mode:
            return
        self.delete("all")
        width = self.max_px or self.winfo_width() or 400
        y = max(self.winfo_height(), int(self.cget("height"))) // 2
        key = font_key(self._font)
        x, ell = getattr(self, "_offset_x", 0), measure(self._font, "…", key)
        for text, color in self._segments:
            w = measure(self._font, text, key)
            if x + w > width:                          # doesn't fit: cut this part, end with '…', stop
                cut = fit_prefix(self._font, text, width - x - ell, key)
                self.create_text(x, y, anchor="w", text=cut.rstrip() + "…", fill=color or self._fg, font=self._font)
                return
            self.create_text(x, y, anchor="w", text=text, fill=color or self._fg, font=self._font)
            x += w

    def _draw_marquee_cycle(self, items: list[tuple[str, str, list[tuple[str, str | None]]]],
                            sep_color: str, x0: float, tag_name: str) -> tuple[float, list[tuple[str, float, float]]]:
        """Draw one full cycle of slides plus a trailing separator under `tag_name`."""
        x = x0
        y = max(self.winfo_height(), int(self.cget("height"))) // 2
        key = font_key(self._font)
        sep = "  ·  "
        sep_w = measure(self._font, sep, key)
        spans: list[tuple[str, float, float]] = []

        for tag, tag_col, segs in items:
            span_start = x - x0
            badge = f"[{tag}] "
            self.create_text(x, y, anchor="w", text=badge, fill=tag_col or self._fg, font=self._font, tags=(tag_name,))
            x += measure(self._font, badge, key)
            for text, color in segs:
                self.create_text(x, y, anchor="w", text=text, fill=color or self._fg, font=self._font, tags=(tag_name,))
                x += measure(self._font, text, key)
            spans.append((tag, span_start, x - x0))
            self.create_text(x, y, anchor="w", text=sep, fill=sep_color, font=self._font, tags=(tag_name,))
            x += sep_w
        return max(1.0, x - x0), spans

    def set_marquee(self, items: list[tuple[str, str, list[tuple[str, str | None]]]], sep_color: str,
                    start_x: float | None = None) -> float:
        """Lay out two back-to-back cycles for seamless right-to-left scrolling with zero gap."""
        if self._anim_timer is not None:
            try:
                self.after_cancel(self._anim_timer)
            except Exception:
                _swallowed("ticker_widgets.SegmentLabel.set_marquee")
            self._anim_timer = None
        self._marquee_mode = True
        self._marquee_spans = []
        self.delete("all")

        canvas_w = float(self.winfo_width() if self.winfo_width() > 1 else (self.max_px or 300))
        x0 = float(start_x if start_x is not None else min(16.0, canvas_w * 0.1))
        w0, spans0 = self._draw_marquee_cycle(items, sep_color, x0, "copy0")
        w1, spans1 = self._draw_marquee_cycle(items, sep_color, x0 + w0, "copy1")
        self._marquee_x = x0
        self._marquee_width = w0
        self._marquee_cycles = [(w0, spans0), (w1, spans1)]
        self._marquee_spans = spans0
        return w0

    def advance_marquee(self, items: list[tuple[str, str, list[tuple[str, str | None]]]], sep_color: str) -> None:
        """Drop the exited first cycle, promote the visible second cycle, and append fresh data behind it."""
        if not self._marquee_mode or len(getattr(self, "_marquee_cycles", [])) < 2:
            self.set_marquee(items, sep_color)
            return
        old_w, _ = self._marquee_cycles[0]
        self.delete("copy0")
        self.addtag_withtag("copy0", "copy1")
        self.dtag("copy1", "copy1")
        self._marquee_x += old_w
        cur_w, cur_spans = self._marquee_cycles[1]
        next_w, next_spans = self._draw_marquee_cycle(items, sep_color, self._marquee_x + cur_w, "copy1")
        self._marquee_width = cur_w
        self._marquee_cycles = [(cur_w, cur_spans), (next_w, next_spans)]
        self._marquee_spans = cur_spans

    def step_marquee(self, dx: float = 1.0) -> bool:
        """Advance the marquee left by `dx` pixels. Returns True when the first cycle has exited left."""
        if not self._marquee_mode:
            return False
        self.move("all", -dx, 0)
        self._marquee_x -= dx
        return (self._marquee_x + self._marquee_width) <= 0.0

    def marquee_tag_at(self, canvas_x: float) -> str | None:
        """Return the slide tag at `canvas_x` on either active marquee cycle, if any."""
        x_off = self._marquee_x
        for cyc_w, spans in getattr(self, "_marquee_cycles", [(self._marquee_width, self._marquee_spans)]):
            rel = canvas_x - x_off
            for tag, start, end in spans:
                if start <= rel <= end:
                    return tag
            x_off += cyc_w
        return None


class Tooltip:
    """Lightweight tooltip for Tkinter widgets with a small hover delay."""
    def __init__(self, widget: tk.Widget, delay_ms: int = 350):
        self.widget = widget
        self.delay_ms = delay_ms
        self.tip_window = None
        self.text = ""
        self._timer = None
        self.widget.bind("<Enter>", self._on_enter, add="+")
        self.widget.bind("<Leave>", self._on_leave, add="+")
        self.widget.bind("<ButtonPress>", self._on_leave, add="+")
        self._lbl = None

    def set_text(self, text: str) -> None:
        self.text = text
        if self.tip_window and self._lbl:
            try:
                self._lbl.configure(text=text)
            except Exception:
                _swallowed("ticker_widgets.Tooltip.set_text")

    def _on_enter(self, event=None) -> None:
        self._cancel()
        if self.text:
            self._timer = self.widget.after(self.delay_ms, self.show)

    def _on_leave(self, event=None) -> None:
        self._cancel()
        self.hide()

    def _cancel(self) -> None:
        if self._timer:
            try:
                self.widget.after_cancel(self._timer)
            except Exception:
                _swallowed("ticker_widgets.Tooltip._cancel")
            self._timer = None

    def show(self) -> None:
        if not self.text or self.tip_window:
            return
        try:
            (left, top, right, bottom), screen_w, screen_h = get_screen_and_work_area()
            x = self.widget.winfo_rootx() + 10
            y = self.widget.winfo_rooty() - 32
            x = max(left + 8, min(x, right - 320))
            if y < top + 10:
                y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6

            self.tip_window = tw = tk.Toplevel(self.widget)
            tw.wm_overrideredirect(True)
            tw.wm_attributes("-topmost", True)
            t_bg = getattr(self.widget, "_tip_bg", BG_CARD)
            t_fg = getattr(self.widget, "_tip_fg", TEXT_MAIN)
            t_bd = getattr(self.widget, "_tip_border", BORDER_COLOR)
            tw.configure(bg=t_bd)

            self._lbl = tk.Label(
                tw, text=self.text, justify=tk.LEFT,
                bg=t_bg, fg=t_fg, font=("Segoe UI", 8),
                relief=tk.FLAT, padx=6, pady=3,
                wraplength=420
            )
            self._lbl.pack(padx=1, pady=1)
            tw.wm_geometry(f"+{x}+{y}")
        except Exception:
            _swallowed("ticker_widgets.Tooltip.show")

    def hide(self) -> None:
        if self.tip_window:
            try:
                self.tip_window.destroy()
            except Exception:
                _swallowed("ticker_widgets.Tooltip.hide")
            self.tip_window = None
            self._lbl = None
