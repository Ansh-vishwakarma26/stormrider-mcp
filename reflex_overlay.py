"""Optional Windows target preview for pointer clicks."""

from __future__ import annotations

import ctypes
import math
import os
import queue
import sys
import threading
from typing import Any, Optional

IS_WINDOWS = sys.platform == "win32"
DEFAULT_DELAY_MS = 150
MAX_DELAY_MS = 500
_KEY_COLOR = "#010203"


def is_enabled() -> bool:
    """The preview is opt-in and has no effect on non-Windows hosts."""
    return IS_WINDOWS and os.environ.get("REFLEX_OVERLAY", "0").strip() == "1"


def get_delay_ms() -> int:
    try:
        value = int(os.environ.get("REFLEX_OVERLAY_DELAY_MS", DEFAULT_DELAY_MS))
    except (ValueError, TypeError):
        value = DEFAULT_DELAY_MS
    return max(0, min(MAX_DELAY_MS, value))


def normalize_bbox(box: Any) -> Optional[tuple[int, int, int, int]]:
    """Convert Stormrider's [x, y, width, height] box to screen edges."""
    try:
        if isinstance(box, dict):
            if all(k in box for k in ("left", "top", "right", "bottom")):
                values = [box[k] for k in ("left", "top", "right", "bottom")]
                edges = True
            else:
                values = [box["x"], box["y"], box.get("w", box.get("width")),
                          box.get("h", box.get("height"))]
                edges = False
        elif isinstance(box, (list, tuple)) and len(box) == 4:
            values, edges = box, False
        else:
            return None
        nums = [float(v) for v in values]
        if not all(math.isfinite(v) for v in nums):
            return None
        x, y, a, b = (round(v) for v in nums)
        right, bottom = (a, b) if edges else (x + a, y + b)
        if right <= x or bottom <= y:
            return None
        return x, y, right, bottom
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _configure_window(root) -> int:
    """Style the Tk top-level wrapper and require capture exclusion."""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
    user32.SetWindowLongW.restype = wintypes.LONG
    user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.SetWindowPos.restype = wintypes.BOOL
    hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
    style = user32.GetWindowLongW(hwnd, -20)
    # Layered, transparent to input, tool window, and non-activating.
    ctypes.set_last_error(0)
    result = user32.SetWindowLongW(hwnd, -20, style | 0x80000 | 0x20 | 0x80 | 0x08000000)
    if not result and ctypes.get_last_error():
        raise OSError("Could not set overlay window styles")
    if not user32.SetWindowDisplayAffinity(hwnd, 0x11):
        raise OSError("Capture exclusion is unavailable")
    return hwnd


def _position_window(hwnd: int, x: int, y: int, width: int, height: int) -> None:
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.SetWindowPos.restype = wintypes.BOOL
    # Absolute virtual-desktop coordinates also work on monitors left of the primary.
    if not user32.SetWindowPos(hwnd, wintypes.HWND(-1), x, y, width, height, 0x10):
        raise OSError("Could not position overlay")


class _Overlay:
    """Own all Tk objects on one daemon thread. Requests are serialized."""

    def __init__(self) -> None:
        self.requests: queue.Queue = queue.Queue()
        self.thread: Optional[threading.Thread] = None
        self.lock = threading.Lock()

    def show(self, x: int, y: int, box: Any, delay: int) -> bool:
        done = threading.Event()
        result = []
        with self.lock:
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, daemon=True, name="reflex-overlay")
                self.thread.start()
            self.requests.put((x, y, normalize_bbox(box), delay, done, result))
        # A broken desktop/Tk installation must never prevent a click.
        return done.wait(2.0 + delay / 1000.0) and bool(result and result[0])

    def _run(self) -> None:
        root = None
        try:
            import tkinter as tk

            root = tk.Tk()
            root.withdraw()
            root.overrideredirect(True)
            root.configure(bg=_KEY_COLOR)
            root.wm_attributes("-transparentcolor", _KEY_COLOR)
            root.wm_attributes("-topmost", True)
            canvas = tk.Canvas(root, bg=_KEY_COLOR, highlightthickness=0, borderwidth=0)
            canvas.pack(fill="both", expand=True)
            root.update_idletasks()
            hwnd = _configure_window(root)

            def poll() -> None:
                try:
                    x, y, box, delay, done, result = self.requests.get_nowait()
                except queue.Empty:
                    root.after(10, poll)
                    return
                try:
                    # Bound the preview to the target and a small margin.
                    left, top, right, bottom = box or (x - 8, y - 8, x + 8, y + 8)
                    left, top = min(left, x - 8) - 4, min(top, y - 8) - 4
                    right, bottom = max(right, x + 8) + 4, max(bottom, y + 8) + 4
                    width, height = right - left, bottom - top
                    if width > 32767 or height > 32767:
                        raise ValueError("Target box is too large")
                    color = os.environ.get("REFLEX_OVERLAY_COLOR", "#60cdff") or "#60cdff"
                    canvas.delete("all")
                    canvas.configure(width=width, height=height)
                    if box:
                        canvas.create_rectangle(box[0] - left, box[1] - top,
                                                box[2] - left, box[3] - top,
                                                outline=color, width=2)
                    cx, cy = x - left, y - top
                    canvas.create_oval(cx - 7, cy - 7, cx + 7, cy + 7, outline=color, width=2)
                    canvas.create_oval(cx - 2, cy - 2, cx + 2, cy + 2, fill=color, outline="")
                    root.geometry(f"{width}x{height}")
                    root.deiconify()
                    root.update_idletasks()
                    _position_window(hwnd, left, top, width, height)

                    def hide() -> None:
                        root.withdraw()
                        result.append(True)
                        done.set()
                        root.after(10, poll)

                    root.after(delay, hide)
                except Exception:
                    root.withdraw()
                    done.set()
                    root.after(10, poll)

            root.after(0, poll)
            root.mainloop()
        except Exception:
            # Tk or Win32 may be unavailable in a headless session.
            pass
        finally:
            if root is not None:
                try:
                    root.destroy()
                except Exception:
                    pass
            while True:
                try:
                    *_, done, _result = self.requests.get_nowait()
                    done.set()
                except queue.Empty:
                    break


_overlay = _Overlay()


def show_target(x: float, y: float, bbox: Any = None) -> bool:
    """Preview a target before a click. Failures leave the click path available."""
    if not is_enabled():
        return False
    delay = get_delay_ms()
    if delay <= 0:
        return False
    try:
        return _overlay.show(int(round(x)), int(round(y)), bbox, delay)
    except (TypeError, ValueError, OverflowError, RuntimeError):
        return False
