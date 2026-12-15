"""Stormrider's built-in agent: any model (see reflex_llm) drives the Stormrider tools directly.

    stormrider agent "open the calculator and compute 23 * 47" --model openrouter:anthropic/claude-sonnet-4.5

Same tools and safety as the MCP server: the hub gates every action, moving the mouse pauses the agent,
Esc Esc stops it (the agent cannot undo that). The webcam tool and screenshots are not offered to the
built-in agent: it works on compact text results only.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, List, Optional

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
    "app: reflex_act hotkey keys='win', then reflex_act type text='<app name>', then hotkey keys='enter', "
    "then reflex_wait_settled. "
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


class Agent:
    def __init__(self, model: Optional[str] = None, max_steps: int = 30,
                 on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None):
        self.llm = LLM(model)
        self.max_steps = max_steps
        self.on_event = on_event or (lambda kind, data: None)
        self.tools = agent_tools()
        self.allowed = {t["name"] for t in self.tools}
        self.history: List[Dict[str, Any]] = []  # keeps context across turns (voice conversation)

    def run(self, task: str) -> Dict[str, Any]:
        reflex_client.ensure_hub()
        if _hub_mode() == "stopped":
            return {"ok": False, "text": "Stormrider is stopped (Esc Esc). Resume it from the widget first.", "steps": 0}
        msgs: List[Dict[str, Any]] = [{"role": "system", "content": SYSTEM}, *self.history[-12:],
                                      {"role": "user", "content": task}]
        t0, steps, nudges = time.time(), 0, 0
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
                    res = reflex_mcp.call_tool(name, args)
                text = _result_text(res)
                self.on_event("result", {"name": name, "error": bool(res.get("isError")), "text": text})
                msgs.append({"role": "tool", "tool_call_id": call["id"], "name": name, "content": text})
        return self._finish(task, False, f"Stopped after {self.max_steps} steps without finishing.", steps, t0)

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
                                                         "ollama:qwen3-vl:8b-instruct), e.g. openrouter:anthropic/claude-sonnet-4.5")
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
