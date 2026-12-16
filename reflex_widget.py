"""stormrider-mcp widget — UI client for the local hub (single watcher process).

Fluent / Windows 11 look: semi-transparent rounded pill, Segoe UI Variable,
accent #60cdff, dark card (#202020) with 1px border. Click to expand.

The widget does NOT run a watcher or an HTTP server any more: it polls the hub
(127.0.0.1:8765, token-authenticated) and only draws. The hub is started on
demand (reflex_client.ensure_hub) if it is not running.

Buttons:
    Stop / Resume   global kill switch (hub mode "stopped" / back to "running")
    Ja / Nein       answer a pending confirmation for a risky action
    Quit            closes this window (the hub keeps running for harnesses)
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import reflex_client  # noqa: E402

VERSION = reflex_client.VERSION
DEFAULT_PORT = reflex_client.DEFAULT_PORT

KEY_BG = "#010203"      # transparent key colour on Windows
SURFACE = "#202020"
SURFACE_ALT = "#2b2b2b"
BORDER = "#3a3a3a"
DIVIDER = "#343434"
TEXT = "#ffffff"
MUTED = "#a0a0a0"
FAINT = "#6e6e6e"
ACCENT = "#60cdff"
BTN_FILL = "#323232"
BTN_BORDER = "#474747"
STATE_COLORS = {"ready": "#6ccb5f", "changing": "#f7b955", "initial": "#8a8a8a"}
FLASH_COLOR = ACCENT
ERR_COLOR = "#ff6b6b"
PAUSE_COLOR = "#f7b955"

FONT = "Segoe UI Variable Text"
FONT_FALLBACK = "Segoe UI"
MONO = "Cascadia Mono"
MONO_FALLBACK = "Consolas"

COMPACT = (140, 46)
EXPANDED = (324, 304)
BTN_W, BTN_H, BTN_MARGIN = 92, 28, 16
SMALL_W, SMALL_H = 62, 24


class ReflexWidget:
    def __init__(self, port: int = DEFAULT_PORT) -> None:
        self.port = int(port)
        self.expanded = False
        self._drag = None
        self._moved = False
        self._font = FONT_FALLBACK
        self._mono = MONO_FALLBACK
        self._color = STATE_COLORS["initial"]
        self._last_state = None
        self._state = None
        self._events = []
        self._flash_until = 0.0
        self._pending = []
        self._pending_seen = set()
        self._hub_ok = True
        self._last_ok = time.time()   # last successful poll; the pill closes itself when its hub is gone
        self._snap = None             # (state, events, pending) written by the poll thread, read by the UI thread
        self._lock = threading.Lock()
        self._alive = True
        self._last_rect_post = None
        self._cfg_path = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "stormrider-mcp" / "widget.json"
        self.root = None

    # -- persistence -------------------------------------------------------

    def _load_pos(self):
        try:
            d = json.loads(self._cfg_path.read_text(encoding="utf-8"))
            return int(d["x"]), int(d["y"])
        except Exception:
            return None

    def _save_pos(self, x: int, y: int) -> None:
        try:
            self._cfg_path.parent.mkdir(parents=True, exist_ok=True)
            self._cfg_path.write_text(json.dumps({"x": int(x), "y": int(y)}), encoding="utf-8")
        except Exception:
            pass

    # -- Tk ------------------------------------------------------------------

    def run(self) -> int:
        try:
            reflex_client.ensure_hub(self.port)
        except Exception as exc:
            print(f"[stormrider-mcp] hub not reachable/startable: {exc}", file=sys.stderr)
            return 2
        import tkinter as tk
        import tkinter.font as tkfont

        root = tk.Tk()
        self.root = root
        fams = set(tkfont.families())
        if FONT in fams:
            self._font = FONT
        if MONO in fams:
            self._mono = MONO
        root.title("stormrider-mcp")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            alpha = float(os.environ.get("REFLEX_WIDGET_ALPHA", "0.88"))
            root.attributes("-alpha", max(0.35, min(alpha, 1.0)))
        except Exception:
            try:
                root.attributes("-alpha", 0.88)
            except Exception:
                pass
        root.configure(bg=KEY_BG)
        try:
            root.attributes("-transparentcolor", KEY_BG)
        except Exception:
            pass  # non-Windows: dark rectangle behind the pill

        w, h = COMPACT
        pos = self._load_pos()
        if pos is None:
            x = max(0, root.winfo_screenwidth() // 2 - w // 2)
            y = 24
        else:
            x, y = pos
        self._x, self._y = x, y
        root.geometry(f"{w}x{h}+{x}+{y}")

        self.canvas = tk.Canvas(root, width=w, height=h, bg=KEY_BG, highlightthickness=0, cursor="hand2", bd=0)
        self.canvas.pack()
        self.canvas.bind("<Button-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-1>", self._release)

        self.canvas.bind("<Button-3>", lambda _e: self._quit())  # right-click always closes the pill
        threading.Thread(target=self._poll_loop, daemon=True, name="hub-poll").start()
        self._draw()
        root.after(60, self._tick)
        try:
            root.mainloop()
        finally:
            pass
        return 0

    # -- interaction -------------------------------------------------------

    def _press(self, ev):
        self._drag = (ev.x_root - self._x, ev.y_root - self._y)
        self._moved = False

    def _motion(self, ev):
        if not self._drag:
            return
        dx, dy = self._drag
        nx, ny = ev.x_root - dx, ev.y_root - dy
        if abs(nx - self._x) + abs(ny - self._y) >= 3:
            self._moved = True
        self._x, self._y = nx, ny
        self.root.geometry(f"+{nx}+{ny}")

    def _release(self, ev):
        self._drag = None
        if self._moved:
            self._save_pos(self._x, self._y)
        elif self._hit_action(ev) is None:
            self._toggle()

    def _hit_action(self, ev):
        """Return the action name if the click landed on a panel button."""
        if not self.expanded:
            return None
        cx, cy = ev.x, ev.y
        w, h = EXPANDED
        by = h - BTN_MARGIN - BTN_H
        if self._pending:
            cid = self._pending[0]["id"]
            cy0 = 232
            for label, bx in (("allow", w - BTN_MARGIN - 2 * SMALL_W - 8), ("deny", w - BTN_MARGIN - SMALL_W)):
                if bx <= cx <= bx + SMALL_W and cy0 <= cy <= cy0 + SMALL_H:
                    self._bg("POST", "/confirm", {"id": cid, "allow": label == "allow"})
                    self._pending = []
                    return label
        for name, bx in (("main", BTN_MARGIN), ("quit", w - BTN_MARGIN - BTN_W)):
            if bx <= cx <= bx + BTN_W and by <= cy <= by + BTN_H:
                if name == "quit":
                    self._quit()
                else:
                    self._main_action()
                return name
        return None

    def _main_action(self):
        st = self._state or {}
        mode = (st.get("hub") or {}).get("mode", "running")
        self._bg("POST", "/control", {"action": "stop" if mode == "running" else "resume", "source": "user"})

    def _bg(self, method: str, path: str, body: dict, timeout: float = 2.0) -> None:
        """Hub calls from clicks run in a thread: the pill never waits for the hub."""
        def go():
            try:
                reflex_client._json(method, path, port=self.port, timeout=timeout, body=body)
            except Exception:
                pass
        threading.Thread(target=go, daemon=True).start()

    def _quit(self):
        self._alive = False
        try:
            self.root.destroy()
        except Exception:
            pass

    def _toggle(self):
        self.expanded = not self.expanded
        w, h = EXPANDED if self.expanded else COMPACT
        self.canvas.configure(width=w, height=h)
        self.root.geometry(f"{w}x{h}+{self._x}+{self._y}")
        self._post_rect()
        self._draw()

    # -- window rect (for diff exclusion) -----------------------------------

    def _post_rect(self):
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            hwnd = user32.FindWindowW(None, "stormrider-mcp")
            if not hwnd:
                return
            class RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
            r = RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            rect = [r.left, r.top, r.right - r.left, r.bottom - r.top]
            if rect != self._last_rect_post:
                self._last_rect_post = rect
                self._bg("POST", "/widget_rect", {"x": rect[0], "y": rect[1], "w": rect[2], "h": rect[3]}, 1.0)
        except Exception:
            pass

    # -- painting (Fluent) -------------------------------------------------

    def _rr(self, x1, y1, x2, y2, r, **kw):
        r = min(r, (x2 - x1) / 2, (y2 - y1) / 2)
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
               x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return self.canvas.create_polygon(pts, smooth=True, splinesteps=24, **kw)

    def _status_word(self, st):
        mode = (st.get("hub") or {}).get("mode", "running")
        if mode == "stopped":
            return "stopped"
        if mode == "paused_by_user":
            return "paused"
        return st.get("ui_state", "...")

    def _draw(self):
        c = self.canvas
        c.delete("all")
        w, h = EXPANDED if self.expanded else COMPACT
        st = self._state or {}
        color = self._color
        f, m = self._font, self._mono
        mode = (st.get("hub") or {}).get("mode", "running")

        if not self.expanded:
            self._rr(1, 1, w - 2, h - 2, (h - 2) / 2, fill=SURFACE_ALT, outline=BORDER, width=1)
            cy = h / 2
            c.create_oval(15, cy - 6, 27, cy + 6, fill=color, outline="")
            c.create_text(36, cy, anchor="w", text="reflex", fill=TEXT, font=(f, 9, "bold"))
            c.create_text(w - 14, cy, anchor="e", text=self._status_word(st), fill=MUTED, font=(f, 8))
            return

        self._rr(1, 1, w - 2, h - 2, 12, fill=SURFACE, outline=BORDER, width=1)
        c.create_oval(18, 20, 32, 34, fill=color, outline="")
        c.create_text(42, 19, anchor="w", text="stormrider-mcp", fill=TEXT, font=(f, 11, "bold"))
        c.create_text(42, 35, anchor="w", text=f"screen watcher · hub 127.0.0.1:{self.port}", fill=MUTED, font=(f, 8))
        c.create_line(16, 52, w - 16, 52, fill=DIVIDER)

        def row(y, label, value):
            c.create_text(18, y, anchor="w", text=label, fill=MUTED, font=(f, 8))
            c.create_text(w - 18, y, anchor="e", text=value, fill=TEXT, font=(m, 8))

        stable_s = (st.get("stable_for_ms") or 0) / 1000.0
        row(70, "State", f"{st.get('ui_state', '?')} · {stable_s:.1f} s stable")
        row(92, "Engine", f"{st.get('engine', '?')} · {st.get('fps_idle', 0):g}/{st.get('fps_target', 0):g} fps · {st.get('frames', 0)}f ({st.get('frames_changed', 0)} ch)")
        row(114, "Capture", f"{st.get('capture_ms', 0)} ms · diff {st.get('diff_ms', 0)} ms")
        scr = st.get("screen", [0, 0])
        row(136, "Screen", f"{scr[0]}×{scr[1]} · kf {st.get('keyframes', 0)}/3")
        c.create_line(16, 154, w - 16, 154, fill=DIVIDER)

        if self._pending:
            p = self._pending[0]
            self._rr(12, 162, w - 12, 222, 8, fill="#262626", outline=ACCENT, width=1)
            c.create_text(22, 176, anchor="w", text="Bestätigung nötig – ausführen?", fill=TEXT, font=(f, 9, "bold"))
            c.create_text(22, 194, anchor="w", text=str(p.get("text", ""))[:52], fill=MUTED, font=(m, 8))
            cy0 = 232
            ax = w - BTN_MARGIN - 2 * SMALL_W - 8
            self._rr(ax, cy0, ax + SMALL_W, cy0 + SMALL_H, 6, fill=ACCENT, outline=ACCENT, width=1)
            c.create_text(ax + SMALL_W / 2, cy0 + SMALL_H / 2, text="Ja", fill="#0b1220", font=(f, 9, "bold"))
            dx = w - BTN_MARGIN - SMALL_W
            self._rr(dx, cy0, dx + SMALL_W, cy0 + SMALL_H, 6, fill=BTN_FILL, outline=BTN_BORDER, width=1)
            c.create_text(dx + SMALL_W / 2, cy0 + SMALL_H / 2, text="Nein", fill=TEXT, font=(f, 9))
        else:
            ev = self._events[-2:]
            if ev:
                for i, e in enumerate(ev):
                    y = 172 + i * 18
                    c.create_text(18, y, anchor="w", text="›", fill=ACCENT, font=(f, 10, "bold"))
                    c.create_text(32, y, anchor="w", text=f"{e.get('kind', '')}: {e.get('text', '')}"[:48], fill=TEXT, font=(m, 8))
            else:
                c.create_text(18, 172, anchor="w", text="keine Events", fill=FAINT, font=(f, 8))

        if st.get("error") or not self._hub_ok:
            msg = "hub offline – versuche Neustart…" if not self._hub_ok else str(st.get("error"))[:54]
            c.create_text(18, h - 62, anchor="w", text=msg, fill=ERR_COLOR, font=(m, 8))

        by = h - BTN_MARGIN - BTN_H
        label = "Stop" if mode == "running" else "Resume"
        self._rr(BTN_MARGIN, by, BTN_MARGIN + BTN_W, by + BTN_H, 6, fill=BTN_FILL, outline=BTN_BORDER, width=1)
        c.create_text(BTN_MARGIN + BTN_W / 2, by + BTN_H / 2, text=label, fill=TEXT, font=(f, 9))
        qx = w - BTN_MARGIN - BTN_W
        self._rr(qx, by, qx + BTN_W, by + BTN_H, 6, fill=BTN_FILL, outline=BTN_BORDER, width=1)
        c.create_text(qx + BTN_W / 2, by + BTN_H / 2, text="Quit", fill="#ff99a4", font=(f, 9))

    # -- polling -------------------------------------------------------------

    HUB_GONE_S = float(os.environ.get("REFLEX_WIDGET_HUB_GONE_S", "8"))

    def _poll_loop(self):
        """Background thread: fetch state, events, pending confirms. The UI thread never does network I/O."""
        while self._alive:
            try:
                st = reflex_client._json("GET", "/state", port=self.port, timeout=1.0)
                ev = reflex_client._json("GET", "/events", port=self.port, timeout=1.0).get("events", [])
                pd = reflex_client._json("GET", "/confirm/pending", port=self.port, timeout=1.0).get("pending", [])
                with self._lock:
                    self._snap = (st, ev, pd)
                    self._last_ok = time.time()
            except Exception:
                pass
            time.sleep(0.2)

    def _poll(self):
        """Apply the newest snapshot from the poll thread (no I/O here)."""
        with self._lock:
            snap, self._snap, last_ok = self._snap, None, self._last_ok
        self._hub_ok = time.time() - last_ok < 1.5
        if time.time() - last_ok > self.HUB_GONE_S:
            self._quit()  # the hub is gone: do not leave an orphaned pill behind
            return
        if snap is None:
            return
        st, ev, pd = snap
        self._state = st
        self._events = ev
        if ev:
            newest = max(float(e.get("ts", 0)) for e in ev)
            if newest > getattr(self, "_seen_ts", 0.0):
                self._seen_ts = newest
                self._flash_until = time.time() + 1.2
        self._pending = pd
        if pd and self.expanded is False:
            # surface a pending confirmation immediately
            self._toggle()

    def _tick(self):
        try:
            self._poll()
            now = time.time()
            st = self._state or {}
            mode = (st.get("hub") or {}).get("mode", "running")
            if mode == "stopped":
                self._color = ERR_COLOR
            elif not self._hub_ok:
                self._color = ERR_COLOR
            elif mode == "paused_by_user":
                self._color = PAUSE_COLOR
            elif now < self._flash_until:
                self._color = FLASH_COLOR
            else:
                self._color = STATE_COLORS.get(st.get("ui_state", "initial"), "#8a8a8a")
            if self.expanded:
                self._post_rect()
            self._draw()
        except Exception as exc:  # never let a paint error kill the widget
            self._state = {"ui_state": "initial", "error": repr(exc)}
            self._color = ERR_COLOR
            try:
                self._draw()
            except Exception:
                pass
        if self._alive:
            self.root.after(130, self._tick)


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="stormrider-mcp-widget", description="Always-on-top pill for stormrider-mcp")
    p.add_argument("--port", type=int, default=int(os.environ.get("REFLEX_HUB_PORT", DEFAULT_PORT)))
    args = p.parse_args(argv)
    if os.name == "nt":  # one pill per hub port: a second start (manual or by the hub) just exits
        import ctypes
        _mutex = ctypes.windll.kernel32.CreateMutexW(None, False, f"Local\\stormrider-widget-{args.port}")
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return 0
    return ReflexWidget(port=args.port).run()


if __name__ == "__main__":
    raise SystemExit(main())
