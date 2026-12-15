"""Fast Windows GDI screen capture (StretchBlt / BitBlt into a DIB section).

Pure ctypes, no third-party dependencies. Returns raw BGRA bytes; the caller
turns them into a PIL image (``Image.frombuffer(..., "BGRX")``) which is a
C-speed copy, or uses them directly.

Two grabs:
    grab_small_rgb(w, h)  StretchBlt the primary screen straight into a w×h DIB
                          (cheap analysis frame — GDI does the downscale)
    grab_full_rgb()       BitBlt the primary screen 1:1 (keyframe on demand)

DPI: call ``set_thread_dpi_aware()`` on the capture thread first so
GetSystemMetrics / GDI see physical pixels instead of a virtualised size.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from typing import Optional, Tuple

IS_WINDOWS = sys.platform == "win32"

SRCCOPY = 0x00CC0020
COLORONCOLOR = 3
SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_CMONITORS = 80

_user32 = _gdi32 = None
if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    _user32.GetDC.restype = wintypes.HDC
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _user32.GetSystemMetrics.restype = ctypes.c_int
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]

    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.DeleteDC.restype = wintypes.BOOL
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.SetStretchBltMode.restype = ctypes.c_int
    _gdi32.SetStretchBltMode.argtypes = [wintypes.HDC, ctypes.c_int]
    _gdi32.StretchBlt.restype = wintypes.BOOL
    _gdi32.StretchBlt.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD,
    ]
    _gdi32.BitBlt.restype = wintypes.BOOL
    _gdi32.BitBlt.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


if IS_WINDOWS:
    _gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    _gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]


class _Dib:
    """A DIB section selected into its own memory DC."""

    __slots__ = ("hdc", "hbmp", "bits", "width", "height")

    def __init__(self, width: int, height: int, ref_hdc) -> None:
        self.width = int(width)
        self.height = int(height)
        self.hdc = _gdi32.CreateCompatibleDC(ref_hdc)
        if not self.hdc:
            raise ctypes.WinError(ctypes.get_last_error())
        bmi = _BITMAPINFO()
        h = bmi.bmiHeader
        h.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        h.biWidth = self.width
        h.biHeight = -self.height  # top-down
        h.biPlanes = 1
        h.biBitCount = 32
        h.biCompression = 0  # BI_RGB
        bits = ctypes.c_void_p()
        hbmp = _gdi32.CreateDIBSection(self.hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            err = ctypes.get_last_error()
            _gdi32.DeleteDC(self.hdc)
            raise ctypes.WinError(err)
        self.hbmp = hbmp
        self.bits = bits.value
        _gdi32.SelectObject(self.hdc, hbmp)

    def close(self) -> None:
        try:
            if getattr(self, "hdc", None):
                if getattr(self, "hbmp", None):
                    _gdi32.SelectObject(self.hdc, None)
                    _gdi32.DeleteObject(self.hbmp)
                _gdi32.DeleteDC(self.hdc)
        except Exception:
            pass
        self.hdc = self.hbmp = self.bits = None  # type: ignore[assignment]


def set_thread_dpi_aware() -> bool:
    """Make the calling thread DPI-aware (per-monitor v2) so GDI sees physical pixels."""
    if not IS_WINDOWS:
        return False
    try:
        fn = _user32.SetThreadDpiAwarenessContext
        fn.restype = wintypes.HANDLE
        fn.argtypes = [wintypes.HANDLE]
        fn(wintypes.HANDLE(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        return True
    except Exception:
        return False


class GdiCapturer:
    """Primary-screen capture through GDI. Not thread-safe; use from one thread."""

    def __init__(self) -> None:
        if not IS_WINDOWS:
            raise RuntimeError("GDI capture is Windows-only")
        self._hdc_screen = _user32.GetDC(None)
        if not self._hdc_screen:
            raise ctypes.WinError(ctypes.get_last_error())
        self.width = int(_user32.GetSystemMetrics(SM_CXSCREEN))
        self.height = int(_user32.GetSystemMetrics(SM_CYSCREEN))
        self.monitors = int(_user32.GetSystemMetrics(SM_CMONITORS))
        if self.width <= 0 or self.height <= 0:
            _user32.ReleaseDC(None, self._hdc_screen)
            raise RuntimeError("GDI reported an empty screen")
        self._small: Optional[_Dib] = None
        self._small_size: Tuple[int, int] = (0, 0)
        self._full: Optional[_Dib] = None

    # -- grabs -------------------------------------------------------------

    def grab_small_rgb(self, w: int, h: int) -> bytes:
        """StretchBlt the primary screen into a w×h DIB; returns BGRA bytes (w*h*4)."""
        if self._small is None or self._small_size != (w, h):
            if self._small is not None:
                self._small.close()
            self._small = _Dib(w, h, self._hdc_screen)
            self._small_size = (w, h)
            _gdi32.SetStretchBltMode(self._small.hdc, COLORONCOLOR)
        dib = self._small
        ok = _gdi32.StretchBlt(
            dib.hdc, 0, 0, w, h,
            self._hdc_screen, 0, 0, self.width, self.height,
            SRCCOPY,
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(dib.bits, w * h * 4)

    def grab_full_rgb(self) -> bytes:
        """BitBlt the primary screen 1:1; returns BGRA bytes (width*height*4)."""
        if self._full is None:
            self._full = _Dib(self.width, self.height, self._hdc_screen)
        dib = self._full
        ok = _gdi32.BitBlt(dib.hdc, 0, 0, self.width, self.height, self._hdc_screen, 0, 0, SRCCOPY)
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(dib.bits, self.width * self.height * 4)

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        for attr in ("_small", "_full"):
            dib = getattr(self, attr, None)
            if dib is not None:
                dib.close()
                setattr(self, attr, None)
        hdc = getattr(self, "_hdc_screen", None)
        if hdc:
            try:
                _user32.ReleaseDC(None, hdc)
            except Exception:
                pass
            self._hdc_screen = None


def available() -> bool:
    return IS_WINDOWS
