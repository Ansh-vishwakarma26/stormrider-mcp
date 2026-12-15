"""End-to-end loop test: see (reflex_vision) -> act (reflex_motor) on a test window, measured.

    .venv/Scripts/python bench/motor_test.py [--hz 120]

1. find + click 10 targets (6 labelled, 4 icon-only) - hit rate, find ms, move ms
2. find + drag the "Box" into the drop zone
3. track a moving dot for 3 s with live vision (colour tracker) - tracking error
4. takeover: the cursor is moved away mid-move - reaction time until input stops

Safety: refuses to start on a locked desktop; every input is guarded (test window must be in front and
show its content); a real user mouse movement or Esc stops everything.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import statistics
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import reflex_motor as rm  # noqa: E402  (sets DPI awareness)
import reflex_vision as rv  # noqa: E402
from PIL import ImageGrab  # noqa: E402

user32 = ctypes.windll.user32
TITLE = "REFLEX MOTOR TEST"
LOG = HERE / "data" / "motor_window.json"


def desktop_locked() -> bool:
    h = user32.OpenInputDesktop(0, False, 0x0100)
    if not h:
        return True
    ok = user32.SwitchDesktop(h)
    user32.CloseDesktop(h)
    return not ok


def client_rect(hwnd):
    r = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(r))
    p = wintypes.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(p))
    return p.x, p.y, p.x + r.right, p.y + r.bottom


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hz", type=float, default=120)
    args = ap.parse_args()
    if desktop_locked():
        print(json.dumps({"error": "desktop locked - nothing done"}))
        sys.exit(2)

    LOG.parent.mkdir(exist_ok=True)
    LOG.unlink(missing_ok=True)
    win = subprocess.Popen([sys.executable, str(HERE / "target_window.py"), str(LOG), "90"])
    hwnd = 0
    for _ in range(100):
        hwnd = user32.FindWindowW(None, TITLE)
        if hwnd and LOG.exists():
            break
        time.sleep(0.1)
    if not hwnd:
        win.kill()
        sys.exit("test window did not appear")
    print("engines:", rv.warmup())
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.8)
    rect = client_rect(hwnd)

    def guard():
        if user32.GetForegroundWindow() != hwnd or user32.IsIconic(hwnd) or not user32.IsWindowVisible(hwnd):
            return "test window not in front"
        return None

    # pre-flight: the window region must really show our window (OCR sees "Ziel 1")
    shot = ImageGrab.grab(bbox=rect, all_screens=True)
    shot.save(HERE / "data" / "motor_shot.png")
    pre = rv.read(shot)
    if guard() or "Ziel 1" not in pre.get("text", ""):
        win.kill()
        print(json.dumps({"error": "pre-flight failed - window not visible, no input sent", "ocr": pre.get("text", "")[:120]}))
        sys.exit(3)

    res = {"hz": args.hz, "clicks": [], "drag": None, "track": None, "takeover": None}
    names = [f"Ziel {i}" for i in range(1, 7)] + ["roter Stern", "blaues Dreieck", "grünes Quadrat", "gelber Kreis"]
    ocr_cache = rv.engine("ocr")(shot)
    with rm.MotorProcess(hz=args.hz) as m:  # own process: no GIL stalls from the grab thread
        m.require_foreground(hwnd)
        try:
            # 1. find + click
            for name in names:
                f = rv.find(shot, name, use="ocr,vlm", ocr_cache=ocr_cache, mode="precise")
                if not f.get("ok"):
                    res["clicks"].append({"target": name, "found": False, "find_ms": f["ms"]})
                    continue
                sx, sy = rect[0] + f["point"][0], rect[1] + f["point"][1]
                t = time.perf_counter()
                m.click(sx, sy)
                res["clicks"].append({"target": name, "found": True, "source": f["source"], "conf": f["conf"],
                                      "find_ms": f["ms"], "move_click_ms": round((time.perf_counter() - t) * 1000),
                                      "screen": [round(sx), round(sy)]})
                time.sleep(0.05)

            # 2. drag Box -> drop zone
            fb = rv.find(shot, "Box", use="ocr,vlm", ocr_cache=ocr_cache)
            fz = rv.find(shot, "dashed rectangle drop zone above the word Ablage", use="vlm", mode="precise")
            if fb.get("ok") and fz.get("ok"):
                t = time.perf_counter()
                m.drag((rect[0] + fb["point"][0], rect[1] + fb["point"][1]),
                       (rect[0] + fz["point"][0], rect[1] + fz["point"][1]))
                res["drag"] = {"find_ms": [fb["ms"], fz["ms"]], "drag_ms": round((time.perf_counter() - t) * 1000)}

            # 3. track the moving magenta dot with a live colour tracker (screen grabs in a thread)
            latest = {"p": None, "fps": 0}
            stop = threading.Event()

            def tracker():
                n, t0 = 0, time.perf_counter()
                while not stop.is_set():
                    img = np.asarray(ImageGrab.grab(bbox=rect, all_screens=True))[::2, ::2]
                    mask = (img[:, :, 0] > 220) & (img[:, :, 1] < 60) & (img[:, :, 2] > 220)
                    ys, xs = np.nonzero(mask)
                    if len(xs):
                        latest["p"] = (rect[0] + xs.mean() * 2, rect[1] + ys.mean() * 2)
                        m.set_target(latest["p"])
                    n += 1
                latest["fps"] = round(n / (time.perf_counter() - t0), 1)

            th = threading.Thread(target=tracker, daemon=True)
            th.start()
            time.sleep(0.2)
            if latest["p"]:
                m.move_to(*latest["p"])
                errs = m.track(duration=3.0, gain=0.5)
                stop.set()
                th.join()
                tail = errs[len(errs) // 4:]
                res["track"] = {"vision_fps": latest["fps"], "ticks": len(errs),
                                "err_p50_px": round(statistics.median(tail), 1),
                                "err_p95_px": round(sorted(tail)[int(len(tail) * 0.95)], 1)}
            else:
                stop.set()
        except (rm.Takeover, rm.Refused) as e:
            res["aborted"] = f"{type(e).__name__}: {e}"

        # 4. takeover reaction: someone moves the cursor 60 ms into a long move
        if "aborted" not in res:
            t_jump = {}

            def jump():
                time.sleep(0.06)
                t_jump["t"] = time.perf_counter()
                user32.SetCursorPos(rect[0] + 40, rect[1] + 40)

            threading.Thread(target=jump, daemon=True).start()
            try:
                m.move_to(rect[0] + 1200, rect[1] + 760, duration=1.0)
                res["takeover"] = {"detected": False}
            except rm.Takeover as e:
                res["takeover"] = {"detected": True, "reaction_ms": round((time.perf_counter() - t_jump["t"]) * 1000, 1),
                                   "msg": str(e)}
        res["motor"] = m.stats()

    time.sleep(0.4)
    win.terminate()
    time.sleep(0.3)
    log = json.loads(LOG.read_text(encoding="utf-8"))
    clicks = log.get("clicks", [])
    for c in res["clicks"]:
        if not c.get("found"):
            c["hit"] = False
            continue
        near = min(clicks, key=lambda k: math.hypot(k["screen"][0] - c["screen"][0], k["screen"][1] - c["screen"][1]),
                   default=None)
        c["hit"] = bool(near and near["hit"] == c["target"])
    res["click_hit_rate"] = round(sum(c["hit"] for c in res["clicks"]) / max(1, len(res["clicks"])), 3)
    if res["drag"] is not None:
        res["drag"]["in_zone"] = bool(log.get("drag") and log["drag"]["in_zone"])
    (HERE / "results").mkdir(exist_ok=True)
    with open(HERE / "results" / "motor_test.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(res, ensure_ascii=False) + "\n")
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
