"""A/B measurement for the Notepad task (review item 7).

Task: "Öffne Notepad, tippe 'Hallo Reflex', speichere als reflex_test.txt im
Temp-Ordner, schließe Notepad."

Variants (3 runs each):
  A  Hermes, no reflex: after every action a fixed 1 s wait (terminal sleep)
  B  Hermes, reflex tools: reflex_tree + reflex_act + reflex_wait_settled
  C  Claude Code over the stormrider-mcp MCP server (needs a working `claude` login)

Run (desktop must be unlocked!):
    python scripts/ab_notepad.py --runs 3 --variants A,B
    python scripts/ab_notepad.py --runs 1 --variants C

Results are appended to scripts/results/ab_notepad.jsonl and printed as a table.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results" / "ab_notepad.jsonl"
TMP = Path(tempfile.gettempdir())
TARGET = TMP / "reflex_test.txt"
REPO = HERE.parent

TASK = ("Öffne Notepad (notepad.exe), tippe 'Hallo Reflex', speichere die Datei als reflex_test.txt im "
        "Temp-Ordner, und schließe Notepad.")

PROMPTS = {
    "A": (TASK + " WICHTIG: Verwende KEINE reflex_*-Tools. Warte nach jeder Aktion feste 1 Sekunde "
               "(z. B. terminal: sleep 1). Antworte am Ende nur mit: DONE ok=<ja/nein>."),
    "B": (TASK + " Nutze ausschließlich die reflex-Tools: reflex_tree (Fenster finden), reflex_act (type, hotkey, "
               "click), reflex_wait_settled (statt sleep), reflex_look nur wenn der Tree leer ist. "
               "Kein computer_use. Antworte am Ende nur mit: DONE ok=<ja/nein>."),
    "C": ("Nutze AUSSCHLIESSLICH die MCP-Tools des Servers stormrider-mcp (reflex_tree, reflex_act, "
          "reflex_wait_settled, reflex_look; Bash nur um notepad.exe zu starten falls kein Fenster offen ist). "
          "Ein Notepad-Fenster ist evtl. schon offen. " + TASK + " Antworte am Ende nur mit: DONE ok=<ja/nein>."),
}

DURATION_RE = re.compile(r"Duration:\s+(\d+)s")
MESSAGES_RE = re.compile(r"Messages:\s+(\d+)\s+\(1 user,\s+(\d+) tool calls\)")


def parse_hermes(out: str) -> dict:
    dur = DURATION_RE.search(out)
    msg = MESSAGES_RE.search(out)
    return {
        "duration_s": int(dur.group(1)) if dur else None,
        "tool_calls": int(msg.group(2)) if msg else None,
        "tool_lines": len(re.findall(r"⚡ ", out)),
        "vision_lines": out.count("👁️"),
        "images_to_model": out.count("👁️") + len(re.findall(r"computer_use|Computer", out)),
    }


def run_hermes(variant: str, timeout: int = 420) -> dict:
    prompt = PROMPTS.get(variant)
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(["hermes", "chat", "-q", prompt], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, cwd=str(Path.home()))
        out = (proc.stdout or "") + (proc.stderr or "")
        err = None if proc.returncode == 0 else f"exit {proc.returncode}"
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        err = "timeout"
    wall = round(time.perf_counter() - t0, 1)
    m = parse_hermes(out)
    ok_file = TARGET.exists() and "Hallo Reflex" in TARGET.read_text(encoding="utf-8", errors="replace")
    done_ok = "DONE ok=ja" in out or "DONE ok=yes" in out
    return {"variant": variant, "harness": "hermes", "wall_s": wall, "error": err, "file_ok": bool(ok_file),
            "agent_said_ok": bool(done_ok), **m}


def run_claude(timeout: int = 420) -> dict:
    mcp_cfg = TMP / "reflex_mcp_config.json"
    mcp_cfg.write_text(json.dumps({"mcpServers": {"stormrider-mcp": {
        "command": sys.executable, "args": [str(REPO / "reflex_mcp.py")]}}}), encoding="utf-8")
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            ["claude", "-p", PROMPTS["C"], "--output-format", "json", "--mcp-config", str(mcp_cfg),
             "--allowedTools", "mcp__stormrider-mcp__*", "Bash", "--permission-mode", "acceptEdits"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, cwd=str(Path.home()),
        )
        out = proc.stdout or ""
        err = None
        try:
            data = json.loads(out)
            if data.get("terminal_reason") == "api_error" or data.get("is_error"):
                err = f"claude api_error: {data.get('result', '')[:120]}"
            usage = data.get("usage") or {}
            tokens = (usage.get("input_tokens", 0) or 0) + (usage.get("output_tokens", 0) or 0)
            res = {"variant": "C", "harness": "claude", "wall_s": round(time.perf_counter() - t0, 1), "error": err,
                   "tool_calls": data.get("num_turns"), "tokens": tokens,
                   "cost_usd": data.get("total_cost_usd"), "duration_api_ms": data.get("duration_api_ms")}
        except Exception:
            res = {"variant": "C", "harness": "claude", "wall_s": round(time.perf_counter() - t0, 1),
                   "error": err or f"unparseable output: {out[:120]}", "tool_calls": None, "tokens": None}
    except subprocess.TimeoutExpired:
        res = {"variant": "C", "harness": "claude", "wall_s": round(time.perf_counter() - t0, 1),
               "error": "timeout", "tool_calls": None, "tokens": None}
    res["file_ok"] = TARGET.exists() and "Hallo Reflex" in TARGET.read_text(encoding="utf-8", errors="replace")
    return res


def cleanup_target() -> None:
    try:
        TARGET.unlink()
    except FileNotFoundError:
        pass


def notepad_open() -> bool:
    """Never close the user's Notepad windows (unsaved notes!) - the run refuses to start instead."""
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq notepad.exe", "/NH"], capture_output=True,
                             text=True, timeout=15).stdout
        return "notepad.exe" in out.lower()
    except Exception:
        return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--variants", default="A,B")
    args = ap.parse_args()
    variants = [v.strip().upper() for v in args.variants.split(",")]

    # preconditions: unlocked desktop, hub up, notepad.exe available
    import ctypes
    hwnd = ctypes.windll.user32.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(128)
    ctypes.windll.user32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, 128)
    if "Sperrbildschirm" in buf.value or "Lock Screen" in buf.value or "LockApp" in buf.value:
        print("ABORT: desktop is locked — unlock first.", file=sys.stderr)
        return 2
    if not shutil.which("notepad.exe") and not Path(os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "notepad.exe")).exists():
        print("ABORT: notepad.exe not found", file=sys.stderr)
        return 2

    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for v in variants:
        for i in range(args.runs):
            cleanup_target()
            if notepad_open():
                print("ABORT: Notepad is open - close it yourself (this script never kills it)", file=sys.stderr)
                return 4
            if v in ("B", "C"):
                # the hub pauses on real user input; make sure acts are allowed before the run
                sys.path.insert(0, str(REPO))
                try:
                    import reflex_client as _rc
                    r = _rc.control("resume", wait_ms=10000)
                    if not r.get("ok"):
                        # kill switch (2x Esc / Stop) or the user keeps working: respect it, do not override
                        print("ABORT: hub not running:", r.get("error"), file=sys.stderr)
                        return 3
                except Exception as exc:
                    print("resume failed:", exc, file=sys.stderr)
            res = (run_claude() if v == "C" else run_hermes(v))
            res["run"] = i + 1
            rows.append(res)
            with open(RESULTS, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(res, ensure_ascii=False) + "\n")
            print(json.dumps(res, ensure_ascii=False))
    print("\n| Variant | Run | Wall s | Tool calls | Images | File OK | Error |")
    print("|---|---|---|---|---|---|---|")
    for r in rows:
        print(f"| {r['variant']} | {r.get('run')} | {r.get('wall_s')} | {r.get('tool_calls')} | "
              f"{r.get('images_to_model', '–')} | {r.get('file_ok')} | {r.get('error') or ''} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
