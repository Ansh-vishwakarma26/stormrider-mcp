"""Opt-in visual target overlay for Stormrider Reflex actions."""

from __future__ import annotations

import ctypes
import os
import queue
import sys
import threading
from typing import Any, Mapping, Optional, Sequence, Tuple

_TRANSPARENT_KEY = "#010101"
_DEFAULT_COLOR = "#00E5FF"
_DEFAULT_DURATION_MS = 450
_DEFAULT_BOX_SIZE = 28

_event_queue: "queue.Queue[Tuple[int, int, int, int, int, str, str]]" = queue.Queue(maxsize=64)
_worker_lock = threading.Lock()
_worker_started = False


def is_overlay_enabled() -> bool:
    """Return True when the target overlay is explicitly opted into."""
    return os.environ.get("REFLEX_OVERLAY", "").strip() == "1"


def normalize_box(
    x: Optional[float] = None,
    y: Optional[float] = None,
    box: Optional[Sequence[float] | Mapping[str, Any]] = None,
    default_size: int = _DEFAULT_BOX_SIZE,
) -> Optional[Tuple[int, int, int, int]]:
    """Normalize a point or box input into integer (x, y, w, h) coordinates."""
    if box is not None:
        if isinstance(box, Mapping):
            bx = box.get("x", box.get("left", 0))
            by = box.get("y", box.get("top", 0))
            bw = box.get("w", box.get("width", default_size))
            bh = box.get("h", box.get("height", default_size))
        elif len(box) >= 4:
            bx, by, bw, bh = box[0], box[1], box[2], box[3]
        else:
            return None
        w = max(4, int(round(float(bw))))
        h = max(4, int(round(float(bh))))
        return (int(round(float(bx))), int(round(float(by))), w, h)

    if x is not None and y is not None:
        size = max(4, int(round(float(default_size))))
        half = size / 2.0
        return (
            int(round(float(x) - half)),
            int(round(float(y) - half)),
            size,
            size,
        )
    return None


def _apply_win32_click_through(root: Any) -> None:
    """Make the Tk top-level window click-through and non-activating on Windows."""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_TOPMOST = 0x00000008
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_NOACTIVATE = 0x08000000
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(
            hwnd,
            GWL_EXSTYLE,
            style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
        )
    except Exception:
        pass


def _overlay_worker() -> None:
    """Single long-lived Tk worker thread consuming overlay requests from _event_queue."""
    try:
        import tkinter as tk
    except Exception:
        return

    try:
        root = tk.Tk()
        root.withdraw()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg=_TRANSPARENT_KEY)
        try:
            root.attributes("-transparentcolor", _TRANSPARENT_KEY)
        except Exception:
            pass

        canvas = tk.Canvas(root, bg=_TRANSPARENT_KEY, highlightthickness=0, bd=0)
        canvas.pack(fill="both", expand=True)
        root.update_idletasks()
        _apply_win32_click_through(root)

        hide_after_id: Optional[str] = None

        def hide_overlay() -> None:
            nonlocal hide_after_id
            hide_after_id = None
            try:
                root.withdraw()
            except Exception:
                pass

        def poll_queue() -> None:
            nonlocal hide_after_id
            latest = None
            while True:
                try:
                    latest = _event_queue.get_nowait()
                except queue.Empty:
                    break

            if latest is not None:
                bx, by, bw, bh, duration_ms, color, label = latest
                try:
                    root.geometry(f"{bw}x{bh}+{bx}+{by}")
                    canvas.configure(width=bw, height=bh)
                    canvas.delete("all")
                    canvas.create_rectangle(1, 1, max(2, bw - 2), max(2, bh - 2), outline=color, width=2)
                    cx, cy = bw // 2, bh // 2
                    canvas.create_line(max(2, cx - 5), cy, min(bw - 2, cx + 5), cy, fill=color, width=2)
                    canvas.create_line(cx, max(2, cy - 5), cx, min(bh - 2, cy + 5), fill=color, width=2)
                    if label:
                        canvas.create_text(4, 4, text=label, anchor="nw", fill=color)
                    root.deiconify()
                    root.lift()
                    _apply_win32_click_through(root)
                    if hide_after_id is not None:
                        try:
                            root.after_cancel(hide_after_id)
                        except Exception:
                            pass
                    hide_after_id = root.after(max(80, int(duration_ms)), hide_overlay)
                except Exception:
                    pass

            try:
                root.after(16, poll_queue)
            except Exception:
                pass

        root.after(16, poll_queue)
        root.mainloop()
    except Exception:
        pass


def _ensure_worker() -> None:
    global _worker_started
    if _worker_started:
        return
    with _worker_lock:
        if _worker_started:
            return
        t = threading.Thread(target=_overlay_worker, name="reflex-overlay-tk", daemon=True)
        t.start()
        _worker_started = True


def show_target_overlay(
    x: Optional[float] = None,
    y: Optional[float] = None,
    box: Optional[Sequence[float] | Mapping[str, Any]] = None,
    label: str = "",
    duration_ms: int = _DEFAULT_DURATION_MS,
    color: str = _DEFAULT_COLOR,
) -> bool:
    """Display a non-blocking target highlight overlay when REFLEX_OVERLAY=1."""
    if not is_overlay_enabled():
        return False
    norm = normalize_box(x=x, y=y, box=box)
    if norm is None:
        return False
    bx, by, bw, bh = norm
    try:
        _ensure_worker()
        _event_queue.put_nowait((bx, by, bw, bh, int(duration_ms), str(color), str(label)))
        return True
    except Exception:
        return False
