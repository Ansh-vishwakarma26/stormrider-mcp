"""Where does motor jitter come from? Same 2 s circular path at 120 Hz under different conditions.

    .venv/Scripts/python bench/motor_jitter.py

Moves the cursor in a small circle around its current position (no clicks). Stops at once if you move
the mouse. Variants:
  plain          Motor alone
  boost          + time-critical thread priority
  grab           Motor + a screen-grab thread in the same process (like hub capture + motor)
  boost+grab
  proc+grab      Motor in its own process (boosted), screen grabs in the parent
"""

from __future__ import annotations

import ctypes
import json
import math
import multiprocessing as mp
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent)]


def boost():
    k32 = ctypes.windll.kernel32
    k32.SetPriorityClass(k32.GetCurrentProcess(), 0x00008000)  # ABOVE_NORMAL_PRIORITY_CLASS
    k32.SetThreadPriority(k32.GetCurrentThread(), 15)          # THREAD_PRIORITY_TIME_CRITICAL


def run_circle(do_boost: bool, hz: float = 120.0, seconds: float = 2.0):
    import reflex_motor as rm
    if do_boost:
        boost()
    cx, cy = rm.cursor()
    pts = [(cx + 120 * math.cos(a), cy + 120 * math.sin(a))
           for a in [i * 2 * math.pi / 200 for i in range(201)]]
    gaps = []
    with rm.Motor(hz=hz) as m:
        last = [None]
        orig_tick = m._tick

        def tick():
            orig_tick()
            now = time.perf_counter()
            if last[0] is not None:
                gaps.append((now - last[0]) * 1000)
            last[0] = now

        m._tick = tick
        speed = (2 * math.pi * 120) / seconds
        try:
            m.path(pts, speed=speed, hold=False)
        except rm.Takeover as e:
            return {"aborted": str(e)}
        m._send(cx, cy)
    gaps.sort()
    dt = 1000 / hz
    return {"ticks": len(gaps) + 1, "p50_ms": round(gaps[len(gaps) // 2], 2),
            "p99_ms": round(gaps[int(len(gaps) * 0.99)], 2), "max_ms": round(gaps[-1], 2),
            "late_pct": round(100 * sum(g > dt * 1.5 for g in gaps) / len(gaps), 1)}


def grab_loop(stop: threading.Event, counter: dict):
    from PIL import ImageGrab
    while not stop.is_set():
        ImageGrab.grab(all_screens=True).reduce(4)
        counter["n"] += 1


def proc_worker(q):
    q.put(run_circle(True))


def main():
    import reflex_motor  # noqa: F401  (DPI awareness)
    results = {}
    for name in ("plain", "boost", "grab", "boost+grab", "proc+grab"):
        stop, counter = threading.Event(), {"n": 0}
        th = None
        if "grab" in name:
            th = threading.Thread(target=grab_loop, args=(stop, counter), daemon=True)
            th.start()
            time.sleep(0.3)
        t0 = time.perf_counter()
        if name == "proc+grab":
            q = mp.Queue()
            p = mp.Process(target=proc_worker, args=(q,))
            p.start()
            r = q.get(timeout=30)
            p.join()
        else:
            r = run_circle("boost" in name)
        el = time.perf_counter() - t0
        stop.set()
        if th:
            th.join()
            r["grab_fps"] = round(counter["n"] / el, 1)
        results[name] = r
        print(name, r, flush=True)
        if "aborted" in r:
            break
        time.sleep(0.5)
    out = HERE / "results" / "motor_jitter.json"
    out.write_text(json.dumps(results, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
