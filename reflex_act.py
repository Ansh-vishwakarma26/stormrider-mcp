"""stormrider-mcp act — hands for harnesses without their own (click/type/hotkey/scroll/drag/focus).

Two layers:
  1. UI Automation patterns on a tree id from reflex_tree:
     Invoke / Toggle / SelectionItem.Select / Value.SetValue
  2. SendInput fallback at bbox centre (or explicit x,y):
     click, double_click, right_click, type (unicode), hotkey, scroll, drag
     (drag holds the button down across interpolated moves — needed for Paint etc.)

Every action runs DPI-aware (per-monitor v2). Safety (mode gate, confirmation
for risky labels, event log) lives in the hub; this module only executes.
"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes
from typing import Any, Dict, List, Optional, Tuple

IS_WINDOWS = sys.platform == "win32"

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79

_VK = {
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "cmd": 0x5B,
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "space": 0x20,
    "backspace": 0x08, "del": 0x2E, "delete": 0x2E, "ins": 0x2D, "insert": 0x2D,
    "home": 0x24, "end": 0x23, "pgup": 0x21, "pageup": 0x21, "pagedown": 0x22, "pgdn": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "pause": 0x13, "capslock": 0x14,
    "printscreen": 0x2C, "minus": 0xBD, "plus": 0xBB, "comma": 0xBC, "period": 0xBE,
    "slash": 0xBF, "backslash": 0xDC, "semicolon": 0xBA, "quote": 0xDE,
    "bracketleft": 0xDB, "bracketright": 0xDD, "grave": 0xC0,
}
for _i in range(1, 13):
    _VK[f"f{_i}"] = 0x6F + _i
_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x2C, 0x5B, 0x5C, 0x5D, 0x90, 0xA3, 0xA5}

if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("_pad", ctypes.c_byte * 32)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    _user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int]
    _user32.SendInput.restype = ctypes.c_uint
    _user32.MapVirtualKeyW.argtypes = [ctypes.c_uint, ctypes.c_uint]
    _user32.MapVirtualKeyW.restype = ctypes.c_uint
    _user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
    _user32.VkKeyScanW.restype = ctypes.c_short
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetForegroundWindow.restype = ctypes.c_void_p
    _user32.GetWindowTextW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    _user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
    _user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _user32.IsIconic.argtypes = [ctypes.c_void_p]
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD


def set_dpi_aware() -> None:
    if not IS_WINDOWS:
        return
    try:
        fn = _user32.SetThreadDpiAwarenessContext
        fn.restype = wintypes.HANDLE
        fn.argtypes = [wintypes.HANDLE]
        fn(wintypes.HANDLE(-4))
    except Exception:
        pass


# --------------------------------------------------------------------------
# Raw input helpers
# --------------------------------------------------------------------------

def _send(inp: "_INPUT") -> bool:
    return bool(_user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)))


def _mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> bool:
    inp = _INPUT(type=INPUT_MOUSE)
    inp.u.mi = _MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, None)
    return _send(inp)


def _move_abs(x: float, y: float) -> None:
    vx = _user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    vy = _user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    vw = max(2, _user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    vh = max(2, _user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    nx = int(round((x - vx) * 65535.0 / (vw - 1)))
    ny = int(round((y - vy) * 65535.0 / (vh - 1)))
    _mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)


def _send_vk(vk: int, up: bool = False) -> None:
    scan = int(_user32.MapVirtualKeyW(vk, 0))
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in _EXTENDED:
        flags |= KEYEVENTF_EXTENDEDKEY
    inp = _INPUT(type=INPUT_KEYBOARD)
    inp.u.ki = _KEYBDINPUT(vk, scan, flags, 0, None)
    _send(inp)


def _tap_vk(vk: int, hold_s: float = 0.01) -> None:
    _send_vk(vk, False)
    time.sleep(hold_s)
    _send_vk(vk, True)


# --------------------------------------------------------------------------
# Public actions
# --------------------------------------------------------------------------

def click(x: float, y: float, button: str = "left", double: bool = False, *, bbox=None) -> Dict[str, Any]:
    set_dpi_aware()
    preview_target(x, y, bbox)
    down = MOUSEEVENTF_RIGHTDOWN if button == "right" else MOUSEEVENTF_LEFTDOWN
    up = MOUSEEVENTF_RIGHTUP if button == "right" else MOUSEEVENTF_LEFTUP
    _move_abs(x, y)
    time.sleep(0.03)
    _mouse(down)
    time.sleep(0.035)
    _mouse(up)
    if double:
        time.sleep(0.07)
        _mouse(down)
        time.sleep(0.035)
        _mouse(up)
    return {"ok": True, "method": "sendinput_click", "x": x, "y": y}


def preview_target(x: float, y: float, bbox=None) -> None:
    """Show the optional preview without interrupting input if it is unavailable."""
    try:
        import reflex_overlay
        reflex_overlay.show_target(x, y, bbox)
    except Exception:
        pass


def drag(x1: float, y1: float, x2: float, y2: float, duration_ms: int = 500, steps: int = 24) -> Dict[str, Any]:
    """Press, move with interpolated points while the button stays down, release."""
    set_dpi_aware()
    duration_ms = max(120, int(duration_ms))
    steps = max(4, min(int(steps), 120))
    _move_abs(x1, y1)
    time.sleep(0.05)
    _mouse(MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.05)
    try:
        for i in range(1, steps + 1):
            t = i / steps
            _move_abs(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
            time.sleep((duration_ms / 1000.0) / steps)
        time.sleep(0.06)
    finally:
        _mouse(MOUSEEVENTF_LEFTUP)
    return {"ok": True, "method": "sendinput_drag", "from": [x1, y1], "to": [x2, y2], "steps": steps, "duration_ms": duration_ms}


def scroll(direction: str = "down", amount: int = 3, x: Optional[float] = None, y: Optional[float] = None) -> Dict[str, Any]:
    set_dpi_aware()
    if x is not None and y is not None:
        _move_abs(x, y)
        time.sleep(0.03)
    steps = max(1, min(int(amount), 50))
    delta = -120 if direction.lower() in ("down", "unten") else 120
    for _ in range(steps):
        _mouse(MOUSEEVENTF_WHEEL, 0, 0, delta)
        time.sleep(0.035)
    return {"ok": True, "method": "sendinput_wheel", "direction": direction, "amount": steps}


def _parse_key(token: str) -> Tuple[int, bool]:
    t = token.strip().lower()
    if t in _VK:
        return _VK[t], False
    if len(t) == 1:
        ch = t.upper()
        if "A" <= ch <= "Z" or "0" <= ch <= "9":
            return ord(ch), False
        v = _user32.VkKeyScanW(t)
        if v != -1:
            return v & 0xFF, bool((v >> 8) & 1)
    raise ValueError(f"unknown key: {token!r}")


def hotkey(keys: Any) -> Dict[str, Any]:
    set_dpi_aware()
    if isinstance(keys, str):
        tokens = [k for k in keys.replace("-", "+").split("+") if k.strip()]
    else:
        tokens = list(keys)
    parsed = []
    for tok in tokens:
        vk, needs_shift = _parse_key(str(tok))
        parsed.append((vk, needs_shift))
    if not parsed:
        raise ValueError("no keys")
    pressed: List[int] = []
    try:
        if any(ns for _, ns in parsed) and not any(vk == 0x10 for vk, _ in parsed):
            _send_vk(0x10, False)
            pressed.append(0x10)
        for vk, _ in parsed:
            _send_vk(vk, False)
            pressed.append(vk)
            time.sleep(0.012)
        time.sleep(0.02)
    finally:
        for vk in reversed(pressed):
            _send_vk(vk, True)
            time.sleep(0.008)
    return {"ok": True, "method": "sendinput_hotkey", "keys": "+".join(str(t) for t in tokens)}


def type_text(text: str, per_char_s: float = 0.006) -> Dict[str, Any]:
    set_dpi_aware()
    n = 0
    for ch in str(text):
        if ch == "\n":
            _tap_vk(0x0D)
        elif ch == "\t":
            _tap_vk(0x09)
        elif ch == "\r":
            continue
        else:
            data = ch.encode("utf-16-le")
            for i in range(0, len(data), 2):
                unit = int.from_bytes(data[i:i + 2], "little")
                down = _INPUT(type=INPUT_KEYBOARD)
                down.u.ki = _KEYBDINPUT(0, unit, KEYEVENTF_UNICODE, 0, None)
                _send(down)
                up = _INPUT(type=INPUT_KEYBOARD)
                up.u.ki = _KEYBDINPUT(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, None)
                _send(up)
        n += 1
        if per_char_s:
            time.sleep(per_char_s)
    return {"ok": True, "method": "sendinput_unicode_type", "chars": n}


def focus_window(hwnd: int) -> Dict[str, Any]:
    set_dpi_aware()
    h = ctypes.c_void_p(int(hwnd))
    try:
        _user32.ShowWindow(h, 9)  # SW_RESTORE
    except Exception:
        pass
    fg = int(_user32.GetForegroundWindow() or 0)
    cur_tid = _kernel32.GetCurrentThreadId()
    fg_tid = _user32.GetWindowThreadProcessId(ctypes.c_void_p(fg), None) if fg else 0
    tgt_tid = _user32.GetWindowThreadProcessId(h, None)
    attached = []
    for tid in {fg_tid, tgt_tid}:
        if tid and tid != cur_tid:
            try:
                if _user32.AttachThreadInput(cur_tid, tid, True):
                    attached.append(tid)
            except Exception:
                pass
    try:
        _tap_vk(0x12)  # Alt tap unlocks SetForegroundWindow for background processes
        _user32.BringWindowToTop(h)
        ok = bool(_user32.SetForegroundWindow(h))
    finally:
        for tid in attached:
            try:
                _user32.AttachThreadInput(cur_tid, tid, False)
            except Exception:
                pass
    now = int(_user32.GetForegroundWindow() or 0)
    return {"ok": now == int(hwnd), "method": "setforegroundwindow", "hwnd": int(hwnd), "foreground": now}


def foreground_title() -> str:
    if not IS_WINDOWS:
        return ""
    try:
        h = int(_user32.GetForegroundWindow() or 0)
        if not h:
            return ""
        buf = ctypes.create_unicode_buffer(512)
        _user32.GetWindowTextW(ctypes.c_void_p(h), buf, 512)
        return buf.value
    except Exception:
        return ""


# --------------------------------------------------------------------------
# UIA patterns on a tree id
# --------------------------------------------------------------------------

def try_uia_click(ctrl) -> Optional[str]:
    for getter, call, name in (
        ("GetInvokePattern", "Invoke", "invoke"),
        ("GetTogglePattern", "Toggle", "toggle"),
        ("GetSelectionItemPattern", "Select", "select"),
        ("GetExpandCollapsePattern", "Expand", "expand"),
    ):
        try:
            g = getattr(ctrl, getter, None)
            if g is None:
                continue
            pat = g()
            if pat is None:
                continue
            getattr(pat, call)()
            return name
        except Exception:
            continue
    return None


def try_uia_set_value(ctrl, text: str) -> Optional[str]:
    try:
        pat = ctrl.GetValuePattern()
        if pat is None:
            return None
        pat.SetValue(str(text))
        return "value"
    except Exception:
        return None


def try_uia_focus(ctrl) -> bool:
    try:
        ctrl.SetFocus()
        return True
    except Exception:
        return False
