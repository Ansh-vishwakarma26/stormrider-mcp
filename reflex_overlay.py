"""Pre-click visual target overlay for reflex_act.

Draws a click-through, always-on-top, non-activating transparent overlay
highlighting the target bounding box and motor path before a click lands.
Gracefully no-ops on non-Windows platforms, headless environments, or when
disabled via ``REFLEX_OVERLAY=0``.
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from typing import Any, List, Optional, Sequence, Tuple

IS_WINDOWS = sys.platform == "win32"

DEFAULT_DELAY_MS = 150
MAX_DELAY_MS = 500
KEY_BG = "#010203"
DEFAULT_COLOR = "#60cdff"

# Win32 window styles & display affinity constants
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011


def is_enabled() -> bool:
    """Return True if the target overlay is enabled on this platform."""
    if not IS_WINDOWS:
        return False
    val = os.environ.get("REFLEX_OVERLAY", "1").strip().lower()
    return val not in ("0", "false", "no", "off")


def get_delay_ms(delay_ms: Optional[int] = None) -> int:
    """Return the overlay delay in milliseconds, clamped to [0, 500]."""
    if delay_ms is None:
        raw = os.environ.get("REFLEX_OVERLAY_DELAY_MS", str(DEFAULT_DELAY_MS)).strip()
        try:
            delay_ms = int(raw)
        except ValueError:
            delay_ms = DEFAULT_DELAY_MS
    return max(0, min(MAX_DELAY_MS, int(delay_ms)))


def _get_cursor_pos() -> Optional[Tuple[int, int]]:
    if not IS_WINDOWS:
        return None
    try:
        pt = (ctypes.c_long * 2)()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt[0]), int(pt[1])
    except Exception:
        pass
    return None


def _normalize_bbox(bbox: Any) -> Optional[Tuple[int, int, int, int]]:
    """Normalize bbox into (x1, y1, x2, y2) screen pixel coordinates."""
    if bbox is None:
        return None
    try:
        if isinstance(bbox, dict):
            if all(k in bbox for k in ("left", "top", "right", "bottom")):
                return int(bbox["left"]), int(bbox["top"]), int(bbox["right"]), int(bbox["bottom"])
            if all(k in bbox for k in ("x1", "y1", "x2", "y2")):
                return int(bbox["x1"]), int(bbox["y1"]), int(bbox["x2"]), int(bbox["y2"])
            if all(k in bbox for k in ("x", "y", "w", "h")):
                x, y, w, h = int(bbox["x"]), int(bbox["y"]), int(bbox["w"]), int(bbox["h"])
                return x, y, x + w, y + h
            if all(k in bbox for k in ("x", "y", "width", "height")):
                x, y = int(bbox["x"]), int(bbox["y"])
                return x, y, x + int(bbox["width"]), y + int(bbox["height"])
            return None
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            x1, y1, x2, y2 = (int(round(float(v))) for v in bbox)
            if x2 < x1:
                x1, x2 = x2, x1
            if y2 < y1:
                y1, y2 = y2, y1
            return x1, y1, x2, y2
    except Exception:
        return None
    return None


def _make_click_through(hwnd: int) -> None:
    """Apply click-through, non-activating, topmost, and capture-exclusion styles."""
    if not IS_WINDOWS or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        new_style = (
            ex_style
            | WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
        )
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
        try:
            user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass
    except Exception:
        pass


class TargetOverlay:
    """Manages a lightweight, click-through target & motor-path overlay."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._color = os.environ.get("REFLEX_OVERLAY_COLOR", DEFAULT_COLOR).strip() or DEFAULT_COLOR

    def show_target(
        self,
        x: float,
        y: float,
        bbox: Optional[Any] = None,
        start: Optional[Sequence[float]] = None,
        delay_ms: Optional[int] = None,
        watcher: Optional[Any] = None,
    ) -> bool:
        """Display the target overlay briefly before a click.

        Returns True if the overlay was displayed, False on no-op/fallback.
        """
        if not is_enabled():
            return False

        ms = get_delay_ms(delay_ms)
        if ms <= 0:
            return False

        try:
            import tkinter as tk
        except Exception:
            return False

        tx, ty = int(round(float(x))), int(round(float(y)))
        norm_bbox = _normalize_bbox(bbox)
        if start is not None and len(start) >= 2:
            sx, sy = int(round(float(start[0]))), int(round(float(start[1])))
        else:
            cur = _get_cursor_pos()
            sx, sy = cur if cur is not None else (tx, ty)

        # Compute bounding rectangle covering start, target, and bbox
        pad = 24
        xs: List[int] = [sx, tx]
        ys: List[int] = [sy, ty]
        if norm_bbox is not None:
            xs.extend([norm_bbox[0], norm_bbox[2]])
            ys.extend([norm_bbox[1], norm_bbox[3]])

        rx1 = min(xs) - pad
        ry1 = min(ys) - pad
        rx2 = max(xs) + pad
        ry2 = max(ys) + pad
        rw = max(1, rx2 - rx1)
        rh = max(1, ry2 - ry1)
        exclude_rect = [rx1, ry1, rw, rh]

        excluded = False
        if watcher is not None and hasattr(watcher, "add_exclude"):
            try:
                watcher.add_exclude(exclude_rect)
                excluded = True
            except Exception:
                excluded = False

        with self._lock:
            root = None
            try:
                root = tk.Tk()
                root.overrideredirect(True)
                root.attributes("-topmost", True)
                root.configure(bg=KEY_BG)
                root.attributes("-transparentcolor", KEY_BG)
                root.geometry(f"{rw}x{rh}+{rx1}+{ry1}")

                canvas = tk.Canvas(
                    root,
                    width=rw,
                    height=rh,
                    bg=KEY_BG,
                    highlightthickness=0,
                    bd=0,
                )
                canvas.pack(fill="both", expand=True)

                # Draw motor path from start to target
                lsx, lsy = sx - rx1, sy - ry1
                ltx, lty = tx - rx1, ty - ry1
                if (lsx, lsy) != (ltx, lty):
                    canvas.create_line(
                        lsx,
                        lsy,
                        ltx,
                        lty,
                        fill=self._color,
                        width=2,
                        dash=(6, 4),
                    )
                    canvas.create_oval(
                        lsx - 4,
                        lsy - 4,
                        lsx + 4,
                        lsy + 4,
                        fill=self._color,
                        outline="",
                    )

                # Draw target bbox if provided
                if norm_bbox is not None:
                    bx1, by1, bx2, by2 = norm_bbox
                    canvas.create_rectangle(
                        bx1 - rx1,
                        by1 - ry1,
                        bx2 - rx1,
                        by2 - ry1,
                        outline=self._color,
                        width=2,
                    )

                # Draw target reticle at click point
                r = 8
                canvas.create_oval(
                    ltx - r,
                    lty - r,
                    ltx + r,
                    lty + r,
                    outline=self._color,
                    width=2,
                )
                canvas.create_oval(
                    ltx - 2,
                    lty - 2,
                    ltx + 2,
                    lty + 2,
                    fill=self._color,
                    outline="",
                )

                root.update_idletasks()
                hwnd = int(root.winfo_id())
                _make_click_through(hwnd)
                root.update()
                time.sleep(ms / 1000.0)
                return True
            except Exception:
                return False
            finally:
                if root is not None:
                    try:
                        root.destroy()
                    except Exception:
                        pass
                if excluded and watcher is not None and hasattr(watcher, "remove_exclude"):
                    try:
                        watcher.remove_exclude(exclude_rect)
                    except Exception:
                        pass


_default_overlay: Optional[TargetOverlay] = None
_singleton_lock = threading.Lock()


def get_overlay() -> TargetOverlay:
    """Return the module-level TargetOverlay singleton."""
    global _default_overlay
    if _default_overlay is None:
        with _singleton_lock:
            if _default_overlay is None:
                _default_overlay = TargetOverlay()
    return _default_overlay


def highlight_target(
    x: float,
    y: float,
    bbox: Optional[Any] = None,
    start: Optional[Sequence[float]] = None,
    delay_ms: Optional[int] = None,
    watcher: Optional[Any] = None,
) -> bool:
    """Convenience wrapper to show the target overlay before clicking."""
    return get_overlay().show_target(
        x=x,
        y=y,
        bbox=bbox,
        start=start,
        delay_ms=delay_ms,
        watcher=watcher,
    )
