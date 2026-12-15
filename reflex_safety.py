"""stormrider-mcp safety — user takeover, kill switch, risky-action rules.

Low-level Windows hooks (WH_MOUSE_LL / WH_KEYBOARD_LL) run in the hub process:

- REAL (non-injected) mouse/keyboard input  -> hub.note_user_input():
    mode becomes "paused_by_user"; agent actions are refused until the agent
    calls resume AND the user has been idle for >= 1.5 s.
- two Esc key-downs within 500 ms (non-injected) -> hub.kill_switch():
    mode "stopped", pending confirmations denied, running actions abort.
- injected events (LLMHF_INJECTED / LLKHF_INJECTED) — i.e. our own SendInput
  actions — are ignored.
"""

from __future__ import annotations

import ctypes
import re
import sys
import threading
import time
from typing import Any, Callable, Optional

IS_WINDOWS = sys.platform == "win32"

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_QUIT = 0x0012
WM_MOUSEMOVE = 0x0200
LLKHF_INJECTED = 0x10
LLMHF_INJECTED = 0x01
VK_ESCAPE = 0x1B
DOUBLE_ESC_WINDOW_S = 0.5

# Risky target labels (DE + EN) that require a confirmation in the widget.
RISKY_RE = re.compile(
    r"(?i)\b(senden|absenden|abschicken|löschen|entfernen|kaufen|bezahlen|bezahlung|überweisen|"
    r"bestellen|send|delete|remove|erase|buy|pay|purchase|checkout|order|format|formatieren|"
    r"herunterfahren|shutdown|restart)\b"
)


def is_risky(label: str = "", flag: bool = False) -> bool:
    return bool(flag) or bool(RISKY_RE.search(label or ""))


if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _user32.SetWindowsHookExW.restype = ctypes.c_void_p
    _user32.SetWindowsHookExW.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
    _user32.CallNextHookEx.restype = ctypes.c_ssize_t
    _user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t]
    _user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
    _user32.GetMessageW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
    _user32.PostThreadMessageW.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    _kernel32.GetCurrentThreadId.restype = ctypes.c_uint

    class MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", ctypes.wintypes.POINT),
            ("mouseData", ctypes.c_uint32),
            ("flags", ctypes.c_uint32),
            ("time", ctypes.c_uint32),
            ("dwExtraInfo", ctypes.c_void_p),
        ]

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", ctypes.c_uint32),
            ("scanCode", ctypes.c_uint32),
            ("flags", ctypes.c_uint32),
            ("time", ctypes.c_uint32),
            ("dwExtraInfo", ctypes.c_void_p),
        ]

    HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t)


class InputMonitor:
    """WH_MOUSE_LL + WH_KEYBOARD_LL hook thread feeding the hub."""

    def __init__(self, hub: Any) -> None:
        self.hub = hub
        self._thread: Optional[threading.Thread] = None
        self._tid = 0
        self._running = False
        self._hooks: list = []
        self._procs: list = []
        self._last_esc = 0.0
        self._last_move_note = 0.0
        self.installed = False

    def start(self) -> bool:
        if not IS_WINDOWS:
            return False
        self._running = True
        self._thread = threading.Thread(target=self._run, name="reflex-safety", daemon=True)
        self._thread.start()
        # wait briefly for hook installation
        deadline = time.time() + 2.0
        while time.time() < deadline and self._thread.is_alive() and not self._hooks:
            time.sleep(0.01)
        return bool(self._hooks)

    def stop(self) -> None:
        self._running = False
        if self._tid:
            try:
                _user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.5)
        self._thread = None

    # -- hook thread -------------------------------------------------------

    def _run(self) -> None:
        self._tid = _kernel32.GetCurrentThreadId()
        proc_mouse = HOOKPROC(self._on_mouse)
        proc_kbd = HOOKPROC(self._on_kbd)
        self._procs = [proc_mouse, proc_kbd]
        try:
            h_mouse = _user32.SetWindowsHookExW(WH_MOUSE_LL, proc_mouse, None, 0)
            h_kbd = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc_kbd, None, 0)
        except Exception:
            return
        self._hooks = [h for h in (h_mouse, h_kbd) if h]
        self.installed = len(self._hooks) == 2
        msg = ctypes.wintypes.MSG()
        while self._running:
            ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))
        for h in self._hooks:
            try:
                _user32.UnhookWindowsHookEx(h)
            except Exception:
                pass
        self._hooks = []

    def _on_mouse(self, nCode: int, wParam: int, lParam: int) -> int:
        try:
            if nCode >= 0:
                info = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                if not (info.flags & LLMHF_INJECTED):
                    now = time.time()
                    if wParam != WM_MOUSEMOVE:
                        self.hub.note_user_input()
                    elif now - self._last_move_note >= 0.1:  # throttle move floods
                        self._last_move_note = now
                        self.hub.note_user_input()
        except Exception:
            pass
        return _user32.CallNextHookEx(None, nCode, wParam, lParam)

    def _on_kbd(self, nCode: int, wParam: int, lParam: int) -> int:
        try:
            if nCode >= 0 and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                info = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if not (info.flags & LLKHF_INJECTED):
                    self.hub.note_user_input()
                    if info.vkCode == VK_ESCAPE:
                        now = time.time()
                        if now - self._last_esc <= DOUBLE_ESC_WINDOW_S:
                            self._last_esc = 0.0
                            self.hub.kill_switch()
                        else:
                            self._last_esc = now
        except Exception:
            pass
        return _user32.CallNextHookEx(None, nCode, wParam, lParam)

    # -- direct callback kicks (tests / non-Windows) -----------------------

    def simulate_mouse_event(self, flags: int = 0, message: int = 0x0201) -> None:
        """Feed a synthetic event object through the real callback (tests)."""
        if not IS_WINDOWS:
            if flags & LLMHF_INJECTED == 0:
                self.hub.note_user_input()
            return
        info = MSLLHOOKSTRUCT()
        info.flags = flags
        self._on_mouse(0, message, ctypes.addressof(info))

    def simulate_key_event(self, vk: int = VK_ESCAPE, flags: int = 0) -> None:
        if not IS_WINDOWS:
            if flags & LLKHF_INJECTED == 0:
                self.hub.note_user_input()
            return
        info = KBDLLHOOKSTRUCT()
        info.vkCode = vk
        info.flags = flags
        self._on_kbd(0, WM_KEYDOWN, ctypes.addressof(info))
