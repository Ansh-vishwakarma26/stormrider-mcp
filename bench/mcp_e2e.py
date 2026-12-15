"""End-to-end over MCP (stdio), exactly like Claude Code / Codex would use it - on the test window only.

    .venv/Scripts/python bench/mcp_e2e.py

Starts reflex_mcp.py (which spawns a fresh hub on REFLEX_HUB_PORT, default 8799 here so a running hub on
8765 is left alone), opens the test window and runs: tools/list, reflex_find, reflex_read, reflex_describe,
reflex_check, reflex_act(target=…) clicks, reflex_act drag, then shuts the test hub down.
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
REPO = HERE.parent
sys.path[:0] = [str(HERE), str(REPO)]
ctypes.windll.shcore.SetProcessDpiAwareness(2)
user32 = ctypes.windll.user32
PORT = os.environ.get("REFLEX_HUB_PORT", "8799")
LOG = HERE / "data" / "mcp_window.json"


class Mcp:
    def __init__(self):
        env = dict(os.environ, REFLEX_HUB_PORT=PORT, REFLEX_HUB_PYTHON=sys.executable, PYTHONIOENCODING="utf-8")
        self.p = subprocess.Popen([sys.executable, str(REPO / "reflex_mcp.py")], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True,
                                  encoding="utf-8")
        self.n = 0

    def rpc(self, method, params=None):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def tool(self, name, **args):
        t = time.perf_counter()
        r = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        ms = round((time.perf_counter() - t) * 1000)
        data = json.loads(next(c["text"] for c in r["content"] if c["type"] == "text"))
        return data, ms, r.get("isError")

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=5)


def main():
    out = {}
    m = Mcp()
    m.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e"}})
    tools = [t["name"] for t in m.rpc("tools/list")["result"]["tools"]]
    out["tools"] = tools
    print("tools:", tools)

    LOG.unlink(missing_ok=True)
    win = subprocess.Popen([sys.executable, str(HERE / "target_window.py"), str(LOG), "120"])
    for _ in range(100):
        hwnd = user32.FindWindowW(None, "REFLEX MOTOR TEST")
        if hwnd and LOG.exists():
            break
        time.sleep(0.1)
    try:
        st, ms, _ = m.tool("reflex_control", action="status")
        print("hub:", st.get("mode"), ms, "ms")
        # wait for the vision warm-up (models load in the background on hub start)
        for _ in range(60):
            v = json.loads(json.dumps(m.tool("reflex_control", action="status")[0]))
            ev = " ".join(e.get("text", "") for e in (v.get("hub") or {}).get("events_tail", []) or [])
            time.sleep(0.5)
            if _ > 6:
                break
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.6)
        W = "REFLEX MOTOR TEST"

        r, ms, err = m.tool("reflex_find", query="Ziel 4", window=W)
        out["find_text"] = {"ms": ms, "source": r.get("source"), "conf": r.get("conf"), "point": r.get("point"), "ok": r.get("ok")}
        r, ms, err = m.tool("reflex_find", query="roter Stern", window=W)
        out["find_icon"] = {"ms": ms, "source": r.get("source"), "conf": r.get("conf"), "point": r.get("point"), "ok": r.get("ok")}
        r, ms, err = m.tool("reflex_read", window=W)
        out["read"] = {"ms": ms, "text": r.get("text", "")[:120], "lines": len(r.get("lines", []))}
        r, ms, err = m.tool("reflex_describe", window=W, question="Welche farbigen Formen sind unten zu sehen?")
        out["describe"] = {"ms": ms, "text": r.get("text", "")[:300]}
        r, ms, err = m.tool("reflex_check", window=W, statement="Es gibt einen orangefarbenen Kasten mit dem Wort Box")
        out["check_true"] = {"ms": ms, "answer": r.get("answer")}
        r, ms, err = m.tool("reflex_check", window=W, statement="Auf dem Bildschirm ist ein Video zu sehen")
        out["check_false"] = {"ms": ms, "answer": r.get("answer")}

        clicks = []
        for tgt in ["Ziel 1", "Ziel 6", "blaues Dreieck", "gelber Kreis"]:
            user32.SetForegroundWindow(hwnd)
            r, ms, err = m.tool("reflex_act", action="click", target=tgt, window=W)
            if r.get("blocked") == "paused_by_user":
                m.tool("reflex_control", action="resume", wait_ms=10000)
                r, ms, err = m.tool("reflex_act", action="click", target=tgt, window=W)
            clicks.append({"target": tgt, "ok": r.get("ok"), "ms": ms, "method": r.get("method"),
                           "found": r.get("found"), "error": r.get("error"), "settled": r.get("settled")})
        out["act_clicks"] = clicks

        fb, _, _ = m.tool("reflex_find", query="Box", window=W)
        fz, _, _ = m.tool("reflex_find", query="Ablage", window=W)
        if fb.get("ok") and fz.get("ok"):
            to = [fz["point"][0], fz["point"][1] - 95]  # the drop zone sits above its label
            r, ms, err = m.tool("reflex_act", action="drag", **{"from": fb["point"], "to": to, "duration_ms": 600})
            out["act_drag"] = {"ok": r.get("ok"), "ms": ms, "method": r.get("method"), "error": r.get("error")}
        time.sleep(0.5)
    finally:
        win.terminate()
        time.sleep(0.5)
        try:
            import reflex_client
            reflex_client.shutdown(int(PORT))
        except Exception:
            pass
        m.close()

    log = json.loads(LOG.read_text(encoding="utf-8"))
    out["window_clicks"] = [c["hit"] for c in log.get("clicks", [])]
    out["window_drag"] = log.get("drag")
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / "mcp_e2e.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
