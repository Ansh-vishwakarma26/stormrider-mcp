"""stormrider-mcp act - hands for harnesses without their own (click/type/hotkey/scroll/drag/focus).

Two layers:
  1. UI Automation patterns on a tree id from reflex_tree:
     Invoke / Toggle / SelectionItem.Select / Value.SetValue
  2. SendInput fallback at bbox centre (or explicit x,y):
     click, double_click, right_click, type (unicode), hotkey, scroll, drag
     (drag holds the button down across interpolated moves - needed for Paint etc.)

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
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

_ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

try:
    import reflex_overlay as _overlay
except Exception:
    _overlay = None


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


if IS_WINDOWS:
    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT


def set_dpi_aware() -> None:
    if not IS_WINDOWS:
        return
    try:
        _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            _user32.SetProcessDPIAware()
        except Exception:
            pass


def _send(*inputs: _INPUT) -> int:
    arr = (_INPUT * len(inputs))(*inputs)
    return int(_user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT)))


def _to_abs(x: float, y: float) -> Tuple[int, int]:
    vx = _user32.GetSystemMetrics(76)
    vy = _user32.GetSystemMetrics(77)
    vw = max(1, _user32.GetSystemMetrics(78))
    vh = max(1, _user32.GetSystemMetrics(79))
    nx = int(round(((x - vx) * 65535) / max(1, vw - 1)))
    ny = int(round(((y - vy) * 65535) / max(1, vh - 1)))
    return max(0, min(65535, nx)), max(0, min(65535, ny))


def _mouse_move(x: float, y: float) -> None:
    ax, ay = _to_abs(x, y)
    inp = _INPUT(type=INPUT_MOUSE)
    inp.u.mi = _MOUSEINPUT(ax, ay, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, 0, 0)
    _send(inp)


try:
    import reflex_motor as _motor
except Exception:
    _motor = None


def _maybe_show_overlay(
    tx: float,
    ty: float,
    bbox: Any = None,
    target: Any = None,
    delay_ms: Optional[int] = None,
    watcher: Any = None,
) -> None:
    if _overlay is None or not IS_WINDOWS:
        return
    resolved_bbox = bbox
    if resolved_bbox is None and isinstance(target, dict):
        resolved_bbox = target.get("bbox") or target.get("rect")
    if resolved_bbox is None and target is None:
        return
    if watcher is None:
        try:
            import reflex_core as _core
            watcher = _core.get_watcher(start=False)
        except Exception:
            watcher = None
    try:
        _overlay.highlight_target(
            tx,
            ty,
            bbox=resolved_bbox,
            delay_ms=delay_ms,
            watcher=watcher,
        )
    except Exception:
        pass


def click(
    x: float,
    y: float,
    button: str = "left",
    double: bool = False,
    bbox: Any = None,
    target: Any = None,
    overlay_delay_ms: Optional[int] = None,
    watcher: Any = None,
) -> Dict[str, Any]:
    set_dpi_aware()
    tx, ty = int(round(x)), int(round(y))
    _maybe_show_overlay(
        tx,
        ty,
        bbox=bbox,
        target=target,
        delay_ms=overlay_delay_ms,
        watcher=watcher,
    )
    if _motor is not None:
        _motor.move_to(tx, ty)
    else:
        _mouse_move(tx, ty)
        time.sleep(0.015)
    b = (button or "left").lower()
    down_flag, up_flag = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }.get(b, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))

    reps = 2 if double else 1
    for i in range(reps):
        d = _INPUT(type=INPUT_MOUSE)
        d.u.mi = _MOUSEINPUT(0, 0, 0, down_flag, 0, 0)
        u = _INPUT(type=INPUT_MOUSE)
        u.u.mi = _MOUSEINPUT(0, 0, 0, up_flag, 0, 0)
        _send(d, u)
        if i + 1 < reps:
            time.sleep(0.06)
    return {"ok": True, "method": "sendinput_click", "x": tx, "y": ty, "button": b, "double": double}


def drag(x1: float, y1: float, x2: float, y2: float, button: str = "left", steps: int = 12, duration_ms: int = 180) -> Dict[str, Any]:
    set_dpi_aware()
    b = (button or "left").lower()
    down_flag, up_flag = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }.get(b, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))

    _mouse_move(x1, y1)
    time.sleep(0.02)
    d = _INPUT(type=INPUT_MOUSE)
    d.u.mi = _MOUSEINPUT(0, 0, 0, down_flag, 0, 0)
    _send(d)

    n = max(2, int(steps))
    dt = max(0.004, (duration_ms / 1000.0) / n)
    for i in range(1, n + 1):
        t = i / n
        _mouse_move(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
        time.sleep(dt)

    u = _INPUT(type=INPUT_MOUSE)
    u.u.mi = _MOUSEINPUT(0, 0, 0, up_flag, 0, 0)
    _send(u)
    return {"ok": True, "method": "sendinput_drag", "from": [int(x1), int(y1)], "to": [int(x2), int(y2)]}


def scroll(x: float, y: float, delta: int = -3) -> Dict[str, Any]:
    """Positive delta = scroll up, negative = scroll down (in wheel clicks)."""
    set_dpi_aware()
    _mouse_move(x, y)
    time.sleep(0.01)
    inp = _INPUT(type=INPUT_MOUSE)
    inp.u.mi = _MOUSEINPUT(0, 0, wintypes.DWORD(int(delta) * 120), MOUSEEVENTF_WHEEL, 0, 0)
    _send(inp)
    return {"ok": True, "method": "sendinput_scroll", "x": int(x), "y": int(y), "delta": int(delta)}


_VK = {
    "ctrl": 0x11, "control": 0x11, "lctrl": 0xA2, "rctrl": 0xA3,
    "alt": 0x12, "menu": 0x12, "lalt": 0xA4, "ralt": 0xA5,
    "shift": 0x10, "lshift": 0xA0, "rshift": 0xA1,
    "win": 0x5B, "lwin": 0x5B, "rwin": 0x5C, "meta": 0x5B,
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "backspace": 0x08, "bs": 0x08, "delete": 0x2E, "del": 0x2E,
    "insert": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "printscreen": 0x2C, "capslock": 0x14,
}


def _resolve_vk(name: str) -> Optional[int]:
    k = name.strip().lower()
    if k in _VK:
        return _VK[k]
    if len(k) == 1 and k.isalnum():
        return ord(k.upper())
    return None


def _tap_vk(vk: int, hold_ms: int = 12) -> None:
    d = _INPUT(type=INPUT_KEYBOARD)
    d.u.ki = _KEYBDINPUT(vk, 0, 0, 0, 0)
    u = _INPUT(type=INPUT_KEYBOARD)
    u.u.ki = _KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, 0)
    _send(d)
    time.sleep(hold_ms / 1000.0)
    _send(u)


def hotkey(keys: List[str]) -> Dict[str, Any]:
    set_dpi_aware()
    vks = [_resolve_vk(k) for k in keys]
    if any(v is None for v in vks):
        return {"ok": False, "error": f"unknown key in {keys!r}"}
    for v in vks:
        inp = _INPUT(type=INPUT_KEYBOARD)
        inp.u.ki = _KEYBDINPUT(v, 0, 0, 0, 0)
        _send(inp)
        time.sleep(0.01)
    for v in reversed(vks):
        inp = _INPUT(type=INPUT_KEYBOARD)
        inp.u.ki = _KEYBDINPUT(v, 0, KEYEVENTF_KEYUP, 0, 0)
        _send(inp)
    return {"ok": True, "method": "sendinput_hotkey", "keys": keys}


def type_text(text: str, per_char_ms: int = 4) -> Dict[str, Any]:
    set_dpi_aware()
    per_char_s = max(0.0, per_char_ms / 1000.0)
    n = 0
    for ch in text:
        if ch == "\n":
            _tap_vk(0x0D)
            n += 1
            continue
        if ch == "\t":
            _tap_vk(0x09)
            n += 1
            continue
        data = ch.encode("utf-16-le")
        for i in range(0, len(data), 2):
            unit = int.from_bytes(data[i:i + 2], "little")
            down = _INPUT(type=INPUT_KEYBOARD)
            down.u.ki = _KEYBDINPUT(0, unit, KEYEVENTF_UNICODE, 0, 0)
            _send(down)
            up = _INPUT(type=INPUT_KEYBOARD)
            up.u.ki = _KEYBDINPUT(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)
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


# --- UIA pattern invocation (when a node from reflex_tree is targeted) -------

_UIA_STATE: Dict[str, Any] = {"ok": None, "err": None}


def _probe_uia() -> bool:
    if _UIA_STATE["ok"] is not None:
        return bool(_UIA_STATE["ok"])
    try:
        import reflex_tree
        _UIA_STATE["ok"] = reflex_tree._import_uia()[0] is not None
    except Exception as exc:
        _UIA_STATE["ok"] = False
        _UIA_STATE["err"] = repr(exc)
    return bool(_UIA_STATE["ok"])


def try_uia_click(ctrl) -> Optional[Dict[str, Any]]:
    if ctrl is None or not _probe_uia():
        return None
    for pat in ("invoke", "toggle", "select", "expand"):
        try:
            getattr(ctrl, pat)()
            return {"ok": True, "method": f"uia_{pat}"}
        except Exception:
            continue
    return None


def try_uia_set_value(ctrl, text: str) -> Optional[Dict[str, Any]]:
    if ctrl is None or not _probe_uia():
        return None
    try:
        vp = ctrl.GetValuePattern()
        if vp is not None:
            vp.SetValue(text)
            return {"ok": True, "method": "uia_set_value", "chars": len(text)}
    except Exception:
        pass
    return None
