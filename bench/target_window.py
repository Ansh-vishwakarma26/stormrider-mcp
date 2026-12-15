"""Test window for the motor/vision loop (no real app is touched).

Shows labelled targets ("Ziel 1".."Ziel 6"), icon-only targets (coloured shapes), a drag box with a drop
zone and a moving magenta dot. Logs every click / drag result to the JSON file given as argv[1]
(screen coordinates, physical px). Closes itself after argv[2] seconds (default 120).
"""

from __future__ import annotations

import ctypes
import json
import math
import sys
import time
import tkinter as tk

ctypes.windll.shcore.SetProcessDpiAwareness(2)

LOG = sys.argv[1]
TTL = float(sys.argv[2]) if len(sys.argv) > 2 else 120.0
X0, Y0, W, H = 140, 140, 1300, 820
TITLE = "REFLEX MOTOR TEST"

root = tk.Tk()
root.title(TITLE)
root.geometry(f"{W}x{H}+{X0}+{Y0}")
root.attributes("-topmost", True)
cv = tk.Canvas(root, width=W, height=H, bg="white", highlightthickness=0)
cv.pack(fill="both", expand=True)

state = {"targets": {}, "clicks": [], "drag": None, "events": []}


def screen(x, y):
    return x + cv.winfo_rootx(), y + cv.winfo_rooty()


def add_target(tid, kind, cx, cy, r, draw):
    draw()
    state["targets"][tid] = {"kind": kind, "center": [cx, cy], "r": r}


# labelled round targets
for i, (cx, cy) in enumerate([(160, 140), (520, 110), (900, 160), (220, 420), (640, 360), (1080, 420)], 1):
    add_target(f"Ziel {i}", "label", cx, cy, 34,
               lambda cx=cx, cy=cy, i=i: (cv.create_oval(cx - 34, cy - 34, cx + 34, cy + 34, fill="#dde6f5", outline="#3060c0", width=3),
                                          cv.create_text(cx, cy, text=f"Ziel {i}", font=("Segoe UI", 13, "bold"))))


def star(cx, cy, r, color):
    pts = []
    for k in range(10):
        a = -math.pi / 2 + k * math.pi / 5
        rr = r if k % 2 == 0 else r * 0.45
        pts += [cx + rr * math.cos(a), cy + rr * math.sin(a)]
    cv.create_polygon(pts, fill=color, outline="")


# icon-only targets (no text): the vision model has to recognise them
add_target("roter Stern", "icon", 380, 640, 30, lambda: star(380, 640, 30, "#e02020"))
add_target("blaues Dreieck", "icon", 560, 640, 30,
           lambda: cv.create_polygon(560, 610, 530, 668, 590, 668, fill="#2050e0", outline=""))
add_target("grünes Quadrat", "icon", 740, 640, 28, lambda: cv.create_rectangle(714, 614, 766, 666, fill="#20a040", outline=""))
add_target("gelber Kreis", "icon", 920, 640, 28, lambda: cv.create_oval(892, 612, 948, 668, fill="#f0c000", outline=""))

# drag: box -> drop zone
cv.create_rectangle(1040, 560, 1240, 720, outline="#888", dash=(6, 4), width=2)
cv.create_text(1140, 735, text="Ablage", font=("Segoe UI", 12))
box = cv.create_rectangle(60, 600, 160, 680, fill="#ff9a3c", outline="#b05a00", width=2)
cv.create_text(110, 640, text="Box", font=("Segoe UI", 13, "bold"), tags=("boxlabel",))
drag = {"on": False, "dx": 0, "dy": 0}

# moving dot
dot = cv.create_oval(0, 0, 0, 0, fill="#ff00ff", outline="")
t_start = time.perf_counter()


def animate():
    t = time.perf_counter() - t_start
    x = 650 + 260 * math.sin(t * 1.1)
    y = 250 + 80 * math.sin(t * 2.3)
    cv.coords(dot, x - 14, y - 14, x + 14, y + 14)
    state["dot"] = screen(x, y)
    root.after(8, animate)


def on_press(e):
    bx0, by0, bx1, by1 = cv.coords(box)
    if bx0 <= e.x <= bx1 and by0 <= e.y <= by1:
        drag.update(on=True, dx=e.x - bx0, dy=e.y - by0)
        return
    sx, sy = screen(e.x, e.y)
    hit = None
    for tid, t in state["targets"].items():
        if math.hypot(e.x - t["center"][0], e.y - t["center"][1]) <= t["r"]:
            hit = tid
    state["clicks"].append({"t": round(time.perf_counter() - t_start, 3), "screen": [sx, sy], "hit": hit})
    flush()


def on_motion(e):
    if drag["on"]:
        x0, y0 = e.x - drag["dx"], e.y - drag["dy"]
        cv.coords(box, x0, y0, x0 + 100, y0 + 80)
        cv.coords("boxlabel", x0 + 50, y0 + 40)


def on_release(e):
    if drag["on"]:
        drag["on"] = False
        bx0, by0, bx1, by1 = cv.coords(box)
        cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
        state["drag"] = {"box_center": [cx, cy], "in_zone": 1040 <= cx <= 1240 and 560 <= cy <= 720}
        flush()


def flush():
    out = {k: v for k, v in state.items()}
    out["targets_screen"] = {tid: {**t, "center": list(screen(*t["center"]))} for tid, t in state["targets"].items()}
    out["hwnd"] = int(root.wm_frame(), 16) if root.wm_frame() else None
    with open(LOG, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)


cv.bind("<ButtonPress-1>", on_press)
cv.bind("<B1-Motion>", on_motion)
cv.bind("<ButtonRelease-1>", on_release)
root.after(300, flush)
root.after(10, animate)
root.after(int(TTL * 1000), root.destroy)
root.mainloop()
flush()
