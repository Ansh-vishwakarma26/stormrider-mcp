"""Stormrider's built-in agent: any model (see reflex_llm) drives the Stormrider tools directly.

    stormrider agent "open the calculator and compute 23 * 47" --model openrouter:anthropic/claude-sonnet-4.5

Same tools and safety as the MCP server: the hub gates every action, moving the mouse pauses the agent,
Esc Esc stops it (the agent cannot undo that). The webcam tool and screenshots are not offered to the
built-in agent: it works on compact text results only.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Dict, List, Optional

import reflex_act
import reflex_client
import reflex_mcp
import reflex_schemas
from reflex_llm import LLM, LLMError

EXCLUDED_TOOLS = {"reflex_camera", "reflex_look"}
MAX_RESULT_CHARS = 3500

SYSTEM = reflex_mcp.INSTRUCTIONS + (
    "\n\nYou are Stormrider's built-in desktop agent on Windows. The user gives you a task (often spoken, "
    "so it may contain transcription errors). Work step by step with the tools; prefer reflex_act with "
    "target='<visible label>' and verify important results with reflex_check or reflex_read. To start an "
    "app: reflex_act action='launch' app='<app name>' (one call; returns when its window is in front). "
    "Be fast: plan several known steps with reflex_do, do not describe/check after every step, verify once at "
    "the end. To draw: ONE reflex_act action='path' with target='<canvas, e.g. Zeichenfläche>' and strokes in "
    "fractions 0..1 of the canvas (e.g. a head as a circle of ~16 points, then body, arms, legs). "
    "Earlier turns of this conversation are done and were verified: answer only about the current task, never "
    "re-judge earlier results from the current screen. "
    "Typing and hotkeys go to whatever window is in front: before type/hotkey, make sure the right window is "
    "in front (reflex_state shows the foreground window; otherwise click into it or use focus_window). "
    "Never type into a window the task is not about. "
    "Results must come from the screen: read them with reflex_read or reflex_check before you answer, never "
    "compute or guess them yourself. Keep going until the "
    "task is done, then answer with ONE short sentence in the user's language saying what you did or found; "
    "it will be read aloud. If you cannot do it safely, say so briefly."
)


def agent_tools() -> List[Dict[str, Any]]:
    return [s for s in reflex_schemas.SCHEMAS if s["name"] not in EXCLUDED_TOOLS]


def _hub_mode() -> Optional[str]:
    try:
        return (reflex_client.state().get("hub") or {}).get("mode")
    except Exception:
        return None


def _result_text(res: Dict[str, Any]) -> str:
    parts = [b.get("text", "") for b in res.get("content") or [] if b.get("type") == "text"]
    text = "\n".join(parts) or "{}"
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + " …(truncated)"
    return text


# words in window titles that say nothing about which app it is
_TITLE_NOISE = {"mozilla", "microsoft", "google", "windows", "neuer", "neues", "new", "tab", "window", "fenster",
                "untitled", "unbenannt", "privates", "private", "browsing", "and", "und", "the", "der", "die", "das"}


def _app_words(title: str) -> List[str]:
    """Words that name the app of a window title: 'Spotify – Neuer Tab — Mozilla Firefox' -> ['firefox'] plus the
    page part words. The last ' - ' / ' — ' segment is usually the app; all parts count, noise words are dropped."""
    words = re.findall(r"[\w\-]{3,}", (title or "").lower())
    return [w for w in words if w not in _TITLE_NOISE and not w.isdigit()]


def _fg_root_hwnd() -> int:
    try:
        import ctypes
        u32 = ctypes.windll.user32
        h = int(u32.GetForegroundWindow() or 0)
        return int(u32.GetAncestor(ctypes.c_void_p(h), 2) or h) if h else 0
    except Exception:
        return 0


def _top_level_hwnds() -> set:
    try:
        import ctypes
        from ctypes import wintypes
        found = set()
        cb = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(
            lambda h, _l: found.add(int(h)) or True)
        ctypes.windll.user32.EnumWindows(cb, 0)
        return found
    except Exception:
        return set()


class Agent:
    def __init__(self, model: Optional[str] = None, max_steps: int = 30,
                 on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None):
        self.llm = LLM(model)
        self.max_steps = max_steps
        self.on_event = on_event or (lambda kind, data: None)
        self.tools = agent_tools()
        self.allowed = {t["name"] for t in self.tools}
        self.history: List[Dict[str, Any]] = []  # keeps context across turns (voice conversation)
        self._opened: set = set()        # hwnds of windows this agent opened (typing allowed there, across turns)
        self._before_launch: set = set()  # top-level windows that existed when the agent pressed the Windows key

    def run(self, task: str) -> Dict[str, Any]:
        reflex_client.ensure_hub()
        if _hub_mode() == "stopped":
            return {"ok": False, "text": "Stormrider is stopped (Esc Esc). Resume it from the widget first.", "steps": 0}
        msgs: List[Dict[str, Any]] = [{"role": "system", "content": SYSTEM}, *self.history[-12:],
                                      {"role": "user", "content": task}]
        t0, steps, nudges = time.time(), 0, 0
        self._touched: List[str] = []   # windows this run has worked with (typing is only allowed there)
        self._task = task
        self._after_win_key, self._launch_hwnd = False, None
        acted, verified, grounding = False, True, 0
        self._last_window = "foreground"
        for steps in range(1, self.max_steps + 1):
            try:
                out = self.llm.chat(msgs, self.tools)
            except LLMError as e:
                return self._finish(task, False, f"Model error: {e}", steps, t0)
            msgs.append(out["assistant"])
            if not out["tool_calls"]:
                if len(out["text"].strip()) < 3 and nudges < 2:  # small models sometimes stop mid-task, silently
                    nudges += 1
                    msgs.append({"role": "user", "content": "You stopped without an answer. Check the current state, "
                                 "finish the task with the tools, then answer in one short sentence."})
                    continue
                if acted and not verified and out["text"].strip() and nudges < 2:
                    nudges += 1
                    verified = True  # ask only once
                    msgs.append({"role": "user", "content": "Before you answer: read the result from the screen "
                                 "(reflex_read or reflex_check) and answer with what is actually shown."})
                    continue
                missing = self._numbers_not_on_screen(out["text"]) if acted else []
                if missing and grounding < 2:
                    grounding += 1
                    msgs.append({"role": "user", "content": f"The number(s) {', '.join(missing)} from your answer are "
                                 "NOT on the screen right now. Do not compute results yourself: finish the task in the "
                                 "app (e.g. press '=' / Enter), read the result with reflex_read, and answer with "
                                 "exactly what the screen shows."})
                    continue
                if missing:
                    return self._finish(task, False, "I could not confirm the result on the screen.", steps, t0)
                return self._finish(task, bool(out["text"].strip()), out["text"].strip() or
                                    "I stopped without a result.", steps, t0)
            for call in out["tool_calls"]:
                name, args = call["name"], call["arguments"] if isinstance(call["arguments"], dict) else {}
                if _hub_mode() == "stopped":
                    return self._finish(task, False, "Stopped by the user (Esc Esc).", steps, t0)
                if name not in self.allowed:
                    res = {"content": [{"type": "text", "text": json.dumps({"error": f"tool {name} not available"})}],
                           "isError": True}
                else:
                    self.on_event("tool", {"name": name, "args": args})
                    refusal = self._typing_guard(name, args)
                    res = ({"content": [{"type": "text", "text": json.dumps(refusal, ensure_ascii=False)}], "isError": True}
                           if refusal else reflex_mcp.call_tool(name, args))
                    self._remember(name, args, res)
                    if str(args.get("window") or "").strip():
                        self._last_window = str(args["window"])
                    if name in ("reflex_act", "reflex_do") and not res.get("isError"):
                        acted = True
                        verified = name == "reflex_do" and any("check" in st or "read" in st
                                                               for st in args.get("steps") or [] if isinstance(st, dict))
                    elif name in ("reflex_read", "reflex_check", "reflex_tree") and not res.get("isError"):
                        verified = True
                text = _result_text(res)
                self.on_event("result", {"name": name, "error": bool(res.get("isError")), "text": text})
                msgs.append({"role": "tool", "tool_call_id": call["id"], "name": name, "content": text})
        return self._finish(task, False, f"Stopped after {self.max_steps} steps without finishing.", steps, t0)

    # ---------------------------------------------------------------- answer grounding
    def _numbers_not_on_screen(self, answer: str) -> List[str]:
        """Numbers (3+ digits) in the answer that the screen does not show - small models like to compute
        results themselves instead of reading them. Digit grouping is ignored (1081 == 1.081)."""
        nums = [m.group(0) for m in re.finditer(r"\d[\d.,'\u202f\u00a0]*\d|\d", answer or "")]
        nums = [n for n in nums if len(re.sub(r"\D", "", n)) >= 3]
        if not nums:
            return []
        try:
            r = reflex_client.read(self._last_window)
            screen = " ".join(ln.get("text", "") for ln in (r.get("lines") or []))
        except Exception:
            return []
        digits_on_screen = {re.sub(r"\D", "", m.group(0)) for m in re.finditer(r"\d[\d.,'\u202f\u00a0 ]*\d|\d", screen)}
        return [n for n in nums if re.sub(r"\D", "", n) not in digits_on_screen]

    # ---------------------------------------------------------------- typing guard
    def _types(self, name: str, args: Dict[str, Any]) -> bool:
        if name == "reflex_act":
            return args.get("action") in ("type", "hotkey") and str(args.get("keys", "")).lower() != "win"
        if name == "reflex_do":  # keys before any click in the plan (a click focuses the window it targets)
            for st in args.get("steps") or []:
                if not isinstance(st, dict):
                    continue
                if any(k in st for k in ("click", "double_click", "right_click")) or \
                        st.get("action") in ("click", "double_click", "right_click", "focus_window"):
                    return False
                if "type" in st or "hotkey" in st or st.get("action") in ("type", "hotkey"):
                    return True
        return False

    def _typing_guard(self, name: str, args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Keystrokes go to the foreground window. Allow them only into a window the task names, a window this
        run opened itself, or the Start menu right after the Windows key."""
        if not self._types(name, args):
            return None
        fg = (reflex_act.foreground_title() or "").strip()
        low = fg.lower()
        hwnd = _fg_root_hwnd()
        if self._after_win_key:  # launching an app: keys may go to the Start menu / search that the Windows key opened
            if self._launch_hwnd in (None, hwnd):
                self._launch_hwnd = hwnd
                return None
            self._after_win_key = False  # something else is in front now: normal rules
        if hwnd and self._before_launch and hwnd not in self._before_launch:
            self._opened.add(hwnd)  # a window that appeared after the agent launched an app via the Windows key
        if hwnd and hwnd in self._opened:
            return None
        said = " ".join([self._task] + [m["content"] for m in self.history if m.get("role") == "user"]).lower()
        if fg and (any(t and (t in low or low in t) for t in self._touched)
                   or (len(low) >= 3 and low in said)
                   or any(re.search(r"\b" + re.escape(w) + r"\b", said) for w in _app_words(fg))):
            return None
        return {"ok": False, "blocked": "foreground_not_confirmed", "foreground": fg[:80],
                "error": "keystrokes would go to a window that this task does not name and that you did not open. "
                         "Do not type there. Bring the window the task is about to the front (click into it or "
                         "focus_window), or open the app via the Windows key. Never type into unrelated windows."}

    def _remember(self, name: str, args: Dict[str, Any], res: Dict[str, Any]) -> None:
        """Typing is allowed into windows the task names or windows this run opened itself. Clicking into some
        other window does NOT make it a typing target (that let a model type into an unrelated document)."""
        if name == "reflex_act":
            if args.get("action") == "hotkey" and str(args.get("keys", "")).lower() == "win" and not res.get("isError"):
                self._after_win_key, self._launch_hwnd = True, None
                self._before_launch = _top_level_hwnds()
            elif args.get("action") not in ("type", "hotkey", "wait_ms") or res.get("isError"):
                self._after_win_key = False  # a click or failed step ends the launch sequence
        elif name == "reflex_do":
            self._after_win_key = False
        if res.get("isError") or name not in ("reflex_act", "reflex_do"):
            return
        try:
            data = json.loads(_result_text(res))
        except Exception:
            return
        if name == "reflex_act" and args.get("action") == "launch" and data.get("hwnd"):
            self._opened.add(int(data["hwnd"]))  # the agent started this app: typing there is fine
        opened = [(data.get("window") or {}).get("after")] if (data.get("window") or {}).get("new_window") else []
        opened += [st.get("new_window") for st in data.get("steps") or [] if isinstance(st, dict) and st.get("new_window")]
        for title in opened:
            t = str(title or "").strip().lower()
            if t and t not in self._touched:
                self._touched.append(t)

    def _finish(self, task: str, ok: bool, text: str, steps: int, t0: float) -> Dict[str, Any]:
        self.history += [{"role": "user", "content": task}, {"role": "assistant", "content": text}]
        res = {"ok": ok, "text": text, "steps": steps, "seconds": round(time.time() - t0, 1), "model": self.llm.name}
        self.on_event("done", res)
        return res


def print_events(kind: str, data: Dict[str, Any]) -> None:
    if kind == "tool":
        args = json.dumps(data["args"], ensure_ascii=False)
        print(f"  → {data['name']} {args[:160]}", flush=True)
    elif kind == "result" and data["error"]:
        print(f"    ✗ {data['text'][:200]}", flush=True)


def run(argv: Optional[List[str]] = None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="stormrider agent", description="let a model of your choice do a desktop task")
    p.add_argument("task", nargs="+", help="what to do, in plain words")
    p.add_argument("--model", "-m", default=None, help="provider:model (default: env STORMRIDER_MODEL or "
                                                         "ollama:qwen3-vl:4b-instruct), e.g. openrouter:anthropic/claude-sonnet-4.5")
    p.add_argument("--max-steps", type=int, default=30)
    a = p.parse_args(argv)
    try:
        agent = Agent(a.model, a.max_steps, print_events)
    except LLMError as e:
        print(f"error: {e}")
        return 2
    print(f"[agent] {agent.llm.name}")
    res = agent.run(" ".join(a.task))
    print(f"[agent] {res['text']}  ({res['steps']} steps, {res.get('seconds')} s)")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(run())
