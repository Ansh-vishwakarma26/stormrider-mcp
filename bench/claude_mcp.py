"""A real MCP client (Claude Code headless) operating a real app with only the reflex tools.

    .venv/Scripts/python bench/claude_mcp.py [calc] [paint]

Opens a FRESH app window itself (never touches existing windows), gives `claude -p` nothing but the
stormrider-mcp MCP tools (no Bash/files), then checks the outcome independently (own OCR / pixels) and closes
the window it opened (Paint without saving).
"""

from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path[:0] = [str(HERE), str(REPO)]
from capture_gt import place, top_windows, wait_new_window, window_rect  # noqa: E402

user32 = ctypes.windll.user32

TASKS = {
    "calc": (["calc.exe"], ["Rechner", "Calculator"],
             "Im offenen Windows-Rechner (Fenstertitel 'Rechner'): berechne 23 × 47 durch Klicks auf die Tasten. "
             "Antworte am Ende nur mit: ERGEBNIS=<Zahl aus der Anzeige>"),
    "paint": (["mspaint.exe"], ["Paint"],
              "Im offenen Paint-Fenster (leere Leinwand): wähle das Pinsel-Werkzeug und zeichne mitten auf die "
              "Leinwand einen Kreis (Kreisbahn als path mit ~24 Punkten, hold=true). Prüfe danach, dass er zu sehen "
              "ist. Speichere nichts und schließe Paint nicht. Antworte am Ende nur mit: FERTIG ok=<ja/nein>"),
}


def run_claude(prompt: str, timeout: int = 300) -> dict:
    cfg = Path(tempfile.gettempdir()) / "reflex_mcp_claude.json"
    cfg.write_text(json.dumps({"mcpServers": {"stormrider-mcp": {
        "command": str(REPO / ".venv" / "Scripts" / "python.exe"), "args": [str(REPO / "reflex_mcp.py")]}}}),
        encoding="utf-8")
    full = ("Nutze ausschließlich die MCP-Tools von stormrider-mcp. Handle nur im genannten Fenster. " + prompt)
    t0 = time.perf_counter()
    # needs a logged-in `claude` CLI (run `claude` once and /login); the desktop app's login is not shared
    proc = subprocess.run(["claude", "-p", full, "--output-format", "json", "--mcp-config", str(cfg),
                           "--strict-mcp-config", "--allowedTools", "mcp__stormrider-mcp__*",
                           "--disallowedTools", "Bash", "Write", "Edit"],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                          cwd=tempfile.gettempdir())
    wall = round(time.perf_counter() - t0, 1)
    try:
        d = json.loads(proc.stdout)
    except Exception:
        return {"wall_s": wall, "error": (proc.stdout or proc.stderr)[:300]}
    return {"wall_s": wall, "turns": d.get("num_turns"), "result": (d.get("result") or "")[:300],
            "is_error": d.get("is_error"), "cost_usd": d.get("total_cost_usd"),
            "api_s": round((d.get("duration_api_ms") or 0) / 1000, 1)}


def main() -> None:
    import reflex_vision as rv
    from PIL import ImageGrab

    out = {}
    for name in sys.argv[1:] or ["calc", "paint"]:
        cmd, needles, prompt = TASKS[name]
        before = top_windows()
        subprocess.Popen(cmd)
        h = wait_new_window(before, needles)
        place(h)
        time.sleep(2.0)
        if not user32.IsWindow(h):  # UWP apps may swap their first frame window
            h = wait_new_window(before, needles)
            place(h)
            time.sleep(1.0)
        try:
            res = run_claude(prompt)
            img = ImageGrab.grab(bbox=window_rect(h), all_screens=True).convert("RGB")
            img.save(HERE / "data" / f"claude_{name}.png")
            if name == "calc":
                res["display_has_1081"] = "1081" in rv.read(img)["text"].replace(".", "").replace(" ", "")
            else:
                import numpy as np
                a = np.asarray(img.crop((img.width // 4, img.height // 3, 3 * img.width // 4, img.height - 60)))
                res["dark_px_on_canvas"] = int((a.mean(axis=2) < 100).sum())
            out[name] = res
            print(name, json.dumps(res, ensure_ascii=False))
        finally:
            user32.PostMessageW(h, 0x0010, 0, 0)
            if name == "paint":
                time.sleep(1.2)
                # the "save?" dialog: answer "don't save" with the keyboard (Tab order varies -> use the hub)
                import reflex_client
                fg = user32.GetForegroundWindow()
                if user32.GetWindow(fg, 4) == h:
                    reflex_client.act({"action": "click", "target": "Nicht speichern"})
    (HERE / "results" / "claude_mcp.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
