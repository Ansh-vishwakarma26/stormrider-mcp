"""Real apps over MCP, pure vision (no reflex_tree ids): Calculator 7 + 8 = 15, Paint: pick brush, draw, verify, close.

    .venv/Scripts/python bench/real_apps.py [calc] [paint]

Guards: opens its own fresh app windows only (aborts if none appears), places them at a fixed rect, and before
every act checks that the target window is in front; otherwise it stops without sending input. Paint is closed
without saving. Uses the hub on REFLEX_HUB_PORT (default 8765).
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
os.environ.setdefault("REFLEX_HUB_PORT", "8765")
from capture_gt import place, top_windows, wait_new_window, window_rect  # noqa: E402
from mcp_e2e import Mcp  # noqa: E402

user32 = ctypes.windll.user32


class Abort(RuntimeError):
    pass


def front(hwnd: int, also_owned: bool = False) -> None:
    for _ in range(3):
        fg = int(user32.GetForegroundWindow() or 0)
        if fg == hwnd or (also_owned and user32.GetWindow(fg, 4) == hwnd):  # GW_OWNER: dialogs of the app
            return
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.3)
    raise Abort("target window not in front - no input sent")


def act(m, hwnd, log, owned=False, **a):
    front(hwnd, owned)
    r, ms, _ = m.tool("reflex_act", **a)
    if r.get("blocked") == "paused_by_user":
        m.tool("reflex_control", action="resume", wait_ms=10000)
        front(hwnd, owned)
        r, ms, _ = m.tool("reflex_act", **a)
    f = r.get("found") or {}
    log.append({"act": {k: v for k, v in a.items() if k not in ("points",)}, "ok": r.get("ok"), "ms": ms,
                "method": r.get("method"), "source": f.get("source"), "conf": f.get("conf"),
                "find_ms": f.get("total_ms"), "error": r.get("error")})
    print(" ", log[-1])
    if r.get("blocked") == "stopped":
        raise Abort("kill switch")
    return r


def calc(m) -> dict:
    log: list = []
    before = top_windows()
    subprocess.Popen(["calc.exe"])
    h = wait_new_window(before, ["Rechner", "Calculator"])
    place(h)
    time.sleep(1.5)
    try:
        W = str(h)
        act(m, h, log, action="hotkey", keys="escape")
        for t in ["7", "Plus-Taste (+)", "8", "Gleich-Taste (=)"]:
            r = act(m, h, log, action="click", target=t, window=W)
            if not r.get("ok"):
                break
        time.sleep(0.4)
        rd, ms, _ = m.tool("reflex_read", window=W)
        ck, ms2, _ = m.tool("reflex_check", window=W, statement="Das Ergebnis in der Anzeige ist 15")
        from PIL import ImageGrab
        ImageGrab.grab(bbox=window_rect(h), all_screens=True).save(HERE / "data" / "calc_after.png")
        out = {"steps": log, "read_ms": ms, "read_text": rd.get("text", "")[:200], "display_has_15": "15" in rd.get("text", ""), "check_15": ck.get("answer"),
               "check_ms": ms2}
    finally:
        user32.PostMessageW(h, 0x0010, 0, 0)
    return out


def paint(m) -> dict:
    log: list = []
    before = top_windows()
    subprocess.Popen(["mspaint.exe"])
    h = wait_new_window(before, ["Paint"])
    place(h)
    time.sleep(2.5)
    out: dict = {"steps": log}
    try:
        W = str(h)
        l, t, r, b = window_rect(h)
        cx, cy = (l + r) // 2, (t + b) // 2 + 120
        ck, _, _ = m.tool("reflex_check", window=W, region=[cx - 150, cy - 150, 300, 300],
                          statement="Dieser Bereich ist komplett weiß und leer")
        if not ck.get("answer"):
            raise Abort("pre-flight: canvas not blank - no input sent")
        act(m, h, log, action="click", target="Pinsel-Werkzeug in der Werkzeugleiste", window=W)
        s = 110
        pts = [[cx - s, cy - s], [cx + s, cy - s], [cx + s, cy + s], [cx - s, cy + s], [cx - s, cy - s]]
        act(m, h, log, action="path", points=pts, hold=True, speed=900)
        time.sleep(0.4)
        ck, ms, _ = m.tool("reflex_check", window=W, region=[cx - 160, cy - 160, 320, 320],
                           statement="Hier ist ein gezeichnetes Quadrat (Umriss) zu sehen")
        out["drawn_square"] = ck.get("answer")
        out["check_ms"] = ms
        user32.PostMessageW(h, 0x0010, 0, 0)  # close -> "save changes?" dialog
        time.sleep(1.2)
        act(m, h, log, owned=True, action="click", target="Nicht speichern", window="foreground")
        time.sleep(1.0)
        out["closed"] = not user32.IsWindow(h)
    finally:
        if user32.IsWindow(h):
            out["closed"] = False
            print("  Paint still open - leaving it for manual close (unsaved)")
    return out


def main() -> None:
    which = sys.argv[1:] or ["calc", "paint"]
    m = Mcp()
    m.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "real_apps"}})
    res = {}
    try:
        for name in which:
            print(name)
            try:
                res[name] = {"calc": calc, "paint": paint}[name](m)
            except Abort as exc:
                res[name] = {"aborted": str(exc)}
                print("  ABORT:", exc)
    finally:
        m.close()
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / "real_apps.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: {kk: vv for kk, vv in v.items() if kk != "steps"} for k, v in res.items()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
