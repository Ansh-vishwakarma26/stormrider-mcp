"""Record a demo: Claude Code (headless, only the Stormrider MCP tools) operates a fresh app window.

    .venv/Scripts/python bench/demo_record.py calc|paint

Records ONLY the rectangle of the app window it opened (nothing else of the desktop), draws the mouse cursor
into the frames, writes bench/data/demo_<task>.gif + .mp4, then checks the outcome independently and closes the
window (Paint without saving). Needs a logged-in `claude` CLI and ffmpeg.
"""

from __future__ import annotations

import ctypes
import json
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from capture_gt import place, top_windows, wait_new_window, window_rect  # noqa: E402
from claude_mcp import TASKS, run_claude  # noqa: E402

user32 = ctypes.windll.user32
FPS = 10
WIDTH = 960


def recorder(h, out_dir: Path, stop: threading.Event, stamps: list):
    from PIL import ImageDraw, ImageGrab
    arrow = [(0, 0), (0, 22), (6, 17), (10, 26), (14, 24), (10, 15), (17, 15)]
    i = 0
    while not stop.is_set():
        t = time.perf_counter()
        l, tp, r, b = window_rect(h)
        if r - l < 50:
            break
        img = ImageGrab.grab(bbox=(l, tp, r, b), all_screens=True).convert("RGB")
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        cx, cy = pt.x - l, pt.y - tp
        if 0 <= cx < img.width and 0 <= cy < img.height:
            d = ImageDraw.Draw(img)
            pts = [(cx + x * 1.6, cy + y * 1.6) for x, y in arrow]
            d.polygon(pts, fill=(255, 255, 255), outline=(0, 0, 0), width=2)
        img = img.resize((WIDTH, round(img.height * WIDTH / img.width)))
        img.save(out_dir / f"f{i:05d}.png")
        stamps.append(t)
        i += 1
        time.sleep(max(0.0, 1 / FPS - (time.perf_counter() - t)))


def main() -> None:
    task = sys.argv[1] if len(sys.argv) > 1 else "calc"
    cmd, needles, prompt = TASKS[task]
    frames = HERE / "data" / f"demo_{task}_frames"
    shutil.rmtree(frames, ignore_errors=True)
    frames.mkdir(parents=True)
    before = top_windows()
    subprocess.Popen(cmd)
    h = wait_new_window(before, needles)
    place(h)
    time.sleep(2.0)
    if not user32.IsWindow(h):
        h = wait_new_window(before, needles)
        place(h)
        time.sleep(1.0)
    stop, stamps = threading.Event(), []
    rec = threading.Thread(target=recorder, args=(h, frames, stop, stamps), daemon=True)
    rec.start()
    try:
        res = run_claude(prompt, timeout=400)
        time.sleep(1.5)  # show the final state
    finally:
        stop.set()
        rec.join(5)
    res["frames"] = len(stamps)
    res["record_s"] = round(stamps[-1] - stamps[0], 1) if stamps else 0
    fps = max(1.0, len(stamps) / max(0.1, res["record_s"]))
    base = HERE / "data" / f"demo_{task}"
    ff = ["ffmpeg", "-y", "-loglevel", "error", "-framerate", f"{fps:.2f}", "-i", str(frames / "f%05d.png")]
    subprocess.run(ff + ["-pix_fmt", "yuv420p", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", str(base) + ".mp4"],
                   check=True)
    subprocess.run(ff + ["-vf", "split[a][b];[a]palettegen=max_colors=128[p];[b][p]paletteuse=dither=bayer",
                         str(base) + ".gif"], check=True)
    res["gif_mb"] = round(Path(str(base) + ".gif").stat().st_size / 1e6, 2)
    try:
        import reflex_vision as rv
        from PIL import ImageGrab
        img = ImageGrab.grab(bbox=window_rect(h), all_screens=True).convert("RGB")
        if task == "calc":
            res["display_has_1081"] = "1081" in rv.read(img)["text"].replace(".", "").replace(" ", "")
    finally:
        user32.PostMessageW(h, 0x0010, 0, 0)
        if task == "paint":
            # Paint shows "save changes?" inside its own window. Click "Nicht speichern" only if OCR reads it
            # (never a VLM guess here) and only while our Paint window is in front.
            time.sleep(1.5)
            import reflex_client
            import reflex_vision as rv
            from PIL import ImageGrab
            l, t, r, b = window_rect(h)
            f = rv.find(ImageGrab.grab(bbox=(l, t, r, b), all_screens=True).convert("RGB"), "Nicht speichern", use="ocr")
            if f.get("ok") and user32.GetForegroundWindow() == h:
                reflex_client.act({"action": "click", "x": f["point"][0] + l, "y": f["point"][1] + t})
                time.sleep(1.0)
            res["paint_closed"] = not user32.IsWindow(h)
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
