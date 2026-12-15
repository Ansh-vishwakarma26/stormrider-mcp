"""Reflex controller prototype: drive the mouse along a path at 60-240 Hz, no model in the loop.

Opens Paint with a blank canvas, draws a house + sun as one continuous set of strokes via
SendInput, measures the achieved rate/jitter, then checks on a screenshot that the strokes
actually landed. Safety: if the real cursor deviates from the commanded position (user grabs
the mouse) or Esc is pressed, the button is released and the run aborts immediately.

    .venv/Scripts/python bench/controller.py [--hz 120] [--speed 1500] [--keep-open]
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

ctypes.windll.shcore.SetProcessDpiAwareness(2)
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from capture_gt import place, top_windows, wait_new_window, window_rect  # noqa: E402
from PIL import Image, ImageGrab  # noqa: E402

user32 = ctypes.windll.user32
winmm = ctypes.windll.winmm

# ---------------------------------------------------------------- SendInput
INPUT_MOUSE = 0
MOVE, LDOWN, LUP, ABSOLUTE, VIRTUALDESK = 0x0001, 0x0002, 0x0004, 0x8000, 0x4000


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


VX, VY = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
VW, VH = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)


def send(x: float, y: float, flags: int = 0) -> None:
    nx = int(round((x - VX) * 65535 / (VW - 1)))
    ny = int(round((y - VY) * 65535 / (VH - 1)))
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(nx, ny, 0, MOVE | ABSOLUTE | VIRTUALDESK | flags, 0, 0)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def cursor():
    p = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def esc_pressed() -> bool:
    return bool(user32.GetAsyncKeyState(0x1B) & 0x8000)


class Abort(Exception):
    pass


# ---------------------------------------------------------------- paths
def densify(pts, step):
    out = [pts[0]]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        n = max(1, int(math.hypot(x1 - x0, y1 - y0) / step))
        out += [(x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n) for i in range(1, n + 1)]
    return out


def drawing(w, h):
    """Strokes in canvas-relative px: house (walls, roof, door) + sun (circle) + rays."""
    s = min(w, h) / 800
    house = [(300, 650), (300, 400), (500, 250), (700, 400), (700, 650), (300, 650)]
    door = [(460, 650), (460, 520), (540, 520), (540, 650)]
    sun = [(1000 + 90 * math.cos(a), 170 + 90 * math.sin(a)) for a in [i * 2 * math.pi / 72 for i in range(73)]]
    rays = [[(1000 + 115 * math.cos(a), 170 + 115 * math.sin(a)), (1000 + 165 * math.cos(a), 170 + 165 * math.sin(a))]
            for a in [i * 2 * math.pi / 8 for i in range(8)]]
    strokes = [house, door, sun] + rays
    return [[(x * s, y * s) for x, y in st] for st in strokes]


# ---------------------------------------------------------------- run
def run_strokes(strokes, origin, hz, speed, tol=12):
    """Play strokes at `hz` ticks/s, cursor speed `speed` px/s. Returns timing stats."""
    ox, oy = origin
    dt = 1.0 / hz
    step = speed * dt
    ticks, late = [], 0
    t_start = time.perf_counter()
    next_t = t_start
    for st in strokes:
        pts = densify(st, step)
        send(ox + pts[0][0], oy + pts[0][1])
        time.sleep(0.02)
        send(ox + pts[0][0], oy + pts[0][1], LDOWN)
        try:
            last_cmd = (ox + pts[0][0], oy + pts[0][1])
            for x, y in pts[1:]:
                # wait for the tick (sleep coarse, spin the last ms)
                while True:
                    rem = next_t - time.perf_counter()
                    if rem <= 0:
                        break
                    if rem > 0.002:
                        time.sleep(rem - 0.0015)
                now = time.perf_counter()
                if now - next_t > dt * 0.5:
                    late += 1
                next_t = max(next_t + dt, now - dt)  # don't try to catch up a big backlog
                # safety: user takeover (real cursor away from commanded) or Esc
                cx, cy = cursor()
                if esc_pressed() or math.hypot(cx - last_cmd[0], cy - last_cmd[1]) > tol:
                    raise Abort(f"user takeover at {cx},{cy} (expected {last_cmd[0]:.0f},{last_cmd[1]:.0f})")
                last_cmd = (ox + x, oy + y)
                send(*last_cmd)
                ticks.append(time.perf_counter())
        finally:
            send(*last_cmd, LUP)
        time.sleep(0.03)
    total = time.perf_counter() - t_start
    gaps = [(b - a) * 1000 for a, b in zip(ticks, ticks[1:])]
    gaps_sorted = sorted(gaps)
    return {
        "ticks": len(ticks), "total_s": round(total, 3),
        "achieved_hz": round(len(ticks) / sum(g / 1000 for g in gaps), 1) if gaps else None,
        "gap_p50_ms": round(gaps_sorted[len(gaps) // 2], 2), "gap_p99_ms": round(gaps_sorted[int(len(gaps) * 0.99)], 2),
        "gap_max_ms": round(max(gaps), 2), "late_ticks": late,
    }


def canvas_is_blank(canvas_box) -> bool:
    """Pre-flight: the canvas region on screen must really be our white Paint canvas."""
    img = ImageGrab.grab(bbox=canvas_box, all_screens=True).convert("L")
    hist = img.histogram()
    return sum(hist[245:]) / (img.width * img.height) > 0.98


def verify(strokes, canvas_box, before, step=6):
    """Fraction of sampled path points where a pixel within 2 px turned dark (was light before)."""
    img = ImageGrab.grab(bbox=canvas_box, all_screens=True).convert("L")
    px, bx = img.load(), before.load()
    hits = n = 0
    for st in strokes:
        for x, y in densify(st, step):
            n += 1
            xi, yi = int(round(x)), int(round(y))
            if any(0 <= xi + dx < img.width and 0 <= yi + dy < img.height
                   and px[xi + dx, yi + dy] < 128 and bx[xi + dx, yi + dy] >= 200
                   for dx in range(-2, 3) for dy in range(-2, 3)):
                hits += 1
    return round(hits / max(1, n), 3), img


def desktop_locked() -> bool:
    """True when the input desktop is not the user's (lock screen / UAC / screensaver)."""
    h = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if not h:
        return True
    ok = user32.SwitchDesktop(h)
    user32.CloseDesktop(h)
    return not ok


def close_without_saving(hwnd, timeout=5.0):
    """WM_CLOSE, then press "Nicht speichern" in Paint's own save prompt (searched inside that window only)."""
    user32.PostMessageW(hwnd, 0x0010, 0, 0)
    try:
        import uiautomation as auto
    except Exception:
        return False
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not user32.IsWindow(hwnd):
            return True
        try:
            root = auto.ControlFromHandle(hwnd)
            for name in ("Nicht speichern", "Don't save"):
                btn = root.ButtonControl(searchDepth=6, Name=name)
                if btn.Exists(0, 0):
                    btn.GetInvokePattern().Invoke()
                    return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hz", type=float, default=120)
    ap.add_argument("--speed", type=float, default=1500, help="cursor speed px/s while drawing")
    ap.add_argument("--keep-open", action="store_true")
    args = ap.parse_args()

    if desktop_locked():
        print(json.dumps({"error": "desktop locked - unlock the PC and run again"}))
        sys.exit(2)
    winmm.timeBeginPeriod(1)  # 1 ms sleep granularity
    blank = HERE / "data" / "reflex_blank.png"
    Image.new("RGB", (1200, 800), "white").save(blank)
    before = top_windows()
    subprocess.Popen(["mspaint.exe", str(blank)])
    hwnd = wait_new_window(before, ["reflex_blank"])
    place(hwnd)
    time.sleep(2.0)
    l, t, r, b = window_rect(hwnd)
    # canvas sits where the bench capture found it: (190..1395, 255..945) window-relative at 100 % zoom
    canvas = (l + 192, t + 258, l + 192 + 1200, t + 258 + 685)
    strokes = drawing(1200, 685)
    saved = cursor()
    result = {"hz_target": args.hz, "speed_px_s": args.speed}
    # pre-flight: never send input unless Paint is in front and the canvas is visibly ours
    if user32.GetForegroundWindow() != hwnd or not canvas_is_blank(canvas):
        result["aborted"] = "pre-flight failed: Paint not in foreground or canvas not visible - no input sent"
        close_without_saving(hwnd)
        winmm.timeEndPeriod(1)
        print(json.dumps(result, indent=1))
        sys.exit(3)
    before = ImageGrab.grab(bbox=canvas, all_screens=True).convert("L")
    try:
        result.update(run_strokes(strokes, canvas[:2], args.hz, args.speed))
        result["aborted"] = None
    except Abort as e:
        result["aborted"] = str(e)
    time.sleep(0.3)
    result["stroke_coverage"], shot = verify(strokes, canvas, before)
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    shot.save(HERE / "data" / "controller_result.png")
    user32.SetCursorPos(*saved)
    if not args.keep_open:
        result["closed_clean"] = close_without_saving(hwnd)
    winmm.timeEndPeriod(1)
    with open(out / "controller.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(result) + "\n")
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
