"""Capture benchmark screenshots with UI Automation ground truth.

Opens a few real Windows apps at a fixed window size, grabs the window as PNG and
dumps the UIA tree (via reflex_tree) as ground truth for the grounding/OCR bench.

    .venv/Scripts/python bench/capture_gt.py

Output: bench/data/<scene>.png + <scene>.json (gitignored, may show your desktop).
"""

from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

ctypes.windll.shcore.SetProcessDpiAwareness(2)  # physical pixels everywhere

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
DATA = HERE / "data"
sys.path.insert(0, str(REPO))

import reflex_tree  # noqa: E402
from PIL import Image, ImageDraw, ImageFont, ImageGrab  # noqa: E402

user32 = ctypes.windll.user32
WIN_RECT = (80, 80, 1600, 1000)  # x, y, w, h (physical px)

NOTEPAD_TEXT = (
    "Hallo Reflex Benchmark 2026\n"
    "Einkaufsliste: Milch, Brot, 12 Eier, Kaffee\n"
    "Termin: Donnerstag 14:30 Uhr, Raum B-217\n"
    "Bestellnummer: RX-48213-KQ\n"
)


def make_test_image(path: Path) -> None:
    """Synthetic picture with known content for the 'identify images/text' check."""
    img = Image.new("RGB", (1200, 800), (245, 245, 240))
    d = ImageDraw.Draw(img)
    d.ellipse((120, 140, 420, 440), fill=(220, 40, 40))           # red circle, left
    d.rectangle((520, 160, 800, 440), fill=(40, 80, 220))         # blue square, middle
    d.polygon([(1000, 140), (860, 440), (1140, 440)], fill=(40, 170, 70))  # green triangle, right
    try:
        font = ImageFont.truetype("arialbd.ttf", 90)
    except Exception:
        font = ImageFont.load_default()
    d.text((300, 560), "REFLEX 42", fill=(20, 20, 20), font=font)
    img.save(path)


def top_windows() -> dict:
    out = {}

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(h, _):
        if user32.IsWindowVisible(h):
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(h, buf, 512)
            if buf.value:
                out[int(h)] = buf.value
        return True

    user32.EnumWindows(cb, 0)
    return out


def wait_new_window(before: dict, needles: list, timeout: float = 15.0) -> int:
    t0 = time.time()
    while time.time() - t0 < timeout:
        for h, t in top_windows().items():
            if h not in before and any(n.lower() in t.lower() for n in needles):
                return h
        time.sleep(0.25)
    raise RuntimeError(f"no new window matching {needles}")


def place(hwnd: int) -> None:
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    x, y, w, h = WIN_RECT
    user32.MoveWindow(hwnd, x, y, w, h, True)
    user32.SetForegroundWindow(hwnd)


def window_rect(hwnd: int):
    r = wintypes.RECT()
    # DWMWA_EXTENDED_FRAME_BOUNDS = 9 -> visible frame without the invisible resize border
    ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r), ctypes.sizeof(r))
    return r.left, r.top, r.right, r.bottom


def capture(scene: str, hwnd: int, extra: dict) -> None:
    place(hwnd)
    time.sleep(2.0)  # let the app settle (animations, ribbon load)
    l, t, r, b = window_rect(hwnd)
    img = ImageGrab.grab(bbox=(l, t, r, b), all_screens=True)
    tree, _ = reflex_tree.dump(hwnd, max_depth=12, max_nodes=600)
    nodes = []
    for n in tree.get("nodes", []):
        x, y, w, h = n["bbox"]
        bx = [x - l, y - t, w, h]  # window-relative
        if w < 4 or h < 4 or bx[0] < 0 or bx[1] < 0 or bx[0] + w > img.width or bx[1] + h > img.height:
            continue
        nodes.append({"role": n["role"], "name": n["name"], "bbox": bx})
    img.save(DATA / f"{scene}.png")
    meta = {"scene": scene, "size": [img.width, img.height], "origin": [l, t], "nodes": nodes, **extra}
    (DATA / f"{scene}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{scene}: {img.width}x{img.height}, {len(nodes)} UIA nodes, tree {tree.get('elapsed_ms')} ms")


def close(hwnd: int) -> None:
    user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE


def main() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    txt = DATA / "reflex_bench_note.txt"
    txt.write_text(NOTEPAD_TEXT, encoding="utf-8")
    pic = DATA / "reflex_bench_shapes.png"
    make_test_image(pic)

    # Chrome with a throwaway profile (Edge auto-signs a fresh profile into the Windows MS account - don't use it)
    import shutil
    import tempfile
    chrome = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    chrome_profile = Path(tempfile.mkdtemp(prefix="reflex_chrome_"))
    page = (HERE / "testpage.html").as_uri()
    scenes = [
        ("notepad", ["notepad.exe", str(txt)], ["reflex_bench_note"], {"text": NOTEPAD_TEXT}, None),
        ("paint", ["mspaint.exe", str(pic)], ["reflex_bench_shapes"],
         {"image": "red circle left, blue square middle, green triangle right, text 'REFLEX 42' below"}, None),
        ("explorer", ["explorer.exe", str(REPO)], [REPO.name], {}, None),
        ("settings", ["explorer.exe", "ms-settings:mousetouchpad"], ["Einstellungen", "Settings"], {}, None),
        ("calculator", ["calc.exe"], ["Rechner", "Calculator"], {}, None),
        ("browser", [chrome, f"--user-data-dir={chrome_profile}", "--no-first-run", "--no-default-browser-check",
                     "--disable-sync", "--force-renderer-accessibility", "--new-window", page], ["Reflex Testseite"], {}, None),
        ("filedialog", ["notepad.exe", str(txt)], ["reflex_bench_note"], {}, "ctrl+o"),
    ]
    only = set(sys.argv[1].split(",")) if len(sys.argv) > 1 else None
    for scene, cmd, needles, extra, keys in scenes:
        if only and scene not in only:
            continue
        before = top_windows()
        try:
            subprocess.Popen(cmd)
            hwnd = wait_new_window(before, needles)
        except Exception as e:
            print(f"{scene}: SKIPPED ({e})")
            continue
        dlg = None
        try:
            if keys:  # open a dialog from the app, capture the dialog instead
                import uiautomation as auto
                place(hwnd)
                time.sleep(1.0)
                before2 = top_windows()
                auto.SendKeys("{Ctrl}o", waitTime=0.1)
                dlg = wait_new_window(before2, ["Öffnen", "Open"])
                capture(scene, dlg, extra)
            else:
                capture(scene, hwnd, extra)
        except Exception as e:
            print(f"{scene}: FAILED ({e})")
        finally:
            if dlg:
                close(dlg)
                time.sleep(0.5)
            close(hwnd)
            time.sleep(1.0)
    time.sleep(2.0)
    shutil.rmtree(chrome_profile, ignore_errors=True)


if __name__ == "__main__":
    main()
