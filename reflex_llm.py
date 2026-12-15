"""Model layer for Stormrider's built-in agent: one small client for many providers.

Pick a model with "provider:model" (flag --model or env STORMRIDER_MODEL):

    openrouter:anthropic/claude-sonnet-4.5   OPENROUTER_API_KEY
    openai:gpt-5-mini                        OPENAI_API_KEY
    gemini:gemini-2.5-flash                  GEMINI_API_KEY      (OpenAI-compatible endpoint)
    anthropic:claude-sonnet-4-5              ANTHROPIC_API_KEY   (native Messages API)
    ollama:qwen3-vl:4b-instruct              local, no key       (OLLAMA_HOST to override)
    lmstudio:<model>                         local, no key
    openai-compat:<model>                    STORMRIDER_BASE_URL + STORMRIDER_API_KEY (any other server)

Keys are read from environment variables only and never logged. No extra dependencies (urllib).

Messages use the OpenAI chat format internally; chat() returns
    {"text": str, "tool_calls": [{"id", "name", "arguments": dict}], "assistant": <message to append>}
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, List, Optional

DEFAULT_MODEL = "ollama:qwen3-vl:4b-instruct"  # instruct (no thinking); 4B: 4.2 GB VRAM at 8k context

PROVIDERS: Dict[str, Dict[str, Optional[str]]] = {
    "openrouter": {"base": "https://openrouter.ai/api/v1", "key": "OPENROUTER_API_KEY"},
    "openai": {"base": "https://api.openai.com/v1", "key": "OPENAI_API_KEY"},
    "gemini": {"base": "https://generativelanguage.googleapis.com/v1beta/openai", "key": "GEMINI_API_KEY"},
    "ollama": {"base": None, "key": None},
    "lmstudio": {"base": "http://localhost:1234/v1", "key": None},
    "openai-compat": {"base": None, "key": "STORMRIDER_API_KEY"},
    "anthropic": {"base": "https://api.anthropic.com/v1", "key": "ANTHROPIC_API_KEY"},
}


class LLMError(RuntimeError):
    pass


def parse_model(spec: Optional[str]) -> tuple:
    spec = (spec or os.environ.get("STORMRIDER_MODEL") or DEFAULT_MODEL).strip()
    provider, _, model = spec.partition(":")
    if provider not in PROVIDERS or not model:
        raise LLMError(f"unknown model spec {spec!r}; use provider:model with provider one of {', '.join(PROVIDERS)}")
    return provider, model


def _post(url: str, body: Dict[str, Any], headers: Dict[str, str], timeout: float) -> Dict[str, Any]:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        raise LLMError(f"HTTP {e.code} from {url.split('/v1')[0]}: {detail}") from None
    except urllib.error.URLError as e:
        raise LLMError(f"cannot reach {url.split('/v1')[0]}: {e.reason}") from None
    except (TimeoutError, OSError) as e:
        raise LLMError(f"no answer from {url.split('/v1')[0]} ({type(e).__name__}); is the model loaded?") from None


class LLM:
    def __init__(self, spec: Optional[str] = None, timeout: float = 180.0, temperature: float = 0.2):
        self.provider, self.model = parse_model(spec)
        self.timeout, self.temperature = timeout, temperature
        p = PROVIDERS[self.provider]
        if self.provider == "ollama":
            host = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
            self.base = (host if host.startswith("http") else "http://" + host).rstrip("/") + "/v1"
        elif self.provider == "openai-compat":
            self.base = (os.environ.get("STORMRIDER_BASE_URL") or "").rstrip("/")
            if not self.base:
                raise LLMError("openai-compat needs STORMRIDER_BASE_URL")
        else:
            self.base = str(p["base"])
        self.key = os.environ.get(str(p["key"])) if p["key"] else None
        if p["key"] and not self.key and self.provider != "openai-compat":
            raise LLMError(f"{self.provider} needs the environment variable {p['key']}")

    @property
    def name(self) -> str:
        return f"{self.provider}:{self.model}"

    def chat(self, messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        if self.provider == "anthropic":
            return self._chat_anthropic(messages, tools)
        if self.provider == "ollama":
            return self._chat_ollama(messages, tools)
        return self._chat_openai(messages, tools)

    # ---------------------------------------------------------------- Ollama native API (sets context size, no thinking)
    def _chat_ollama(self, messages, tools):
        conv = []
        for m in messages:
            m = dict(m)
            if m.get("tool_calls"):
                m["tool_calls"] = [{"function": {"name": c["function"]["name"],
                                                 "arguments": json.loads(c["function"]["arguments"] or "{}")}}
                                   for c in m["tool_calls"]]
            if m["role"] == "tool":
                m = {"role": "tool", "content": m["content"], "tool_name": m.get("name", "")}
            conv.append(m)
        body: Dict[str, Any] = {"model": self.model, "messages": conv, "stream": False, "think": False,
                                "keep_alive": os.environ.get("STORMRIDER_KEEP_ALIVE", "5m"),  # frees VRAM when idle
                                "options": {"num_ctx": int(os.environ.get("STORMRIDER_NUM_CTX", "8192")),
                                            "temperature": self.temperature,
                                            "num_predict": int(os.environ.get("STORMRIDER_MAX_TOKENS", "1024"))}}
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        url = self.base[:-3] + "/api/chat"
        try:
            data = _post(url, body, {}, self.timeout)
        except LLMError as e:
            if "think" not in str(e):
                raise
            body.pop("think")  # model without a thinking switch
            data = _post(url, body, {}, self.timeout)
        msg = data.get("message") or {}
        calls = [{"id": uuid.uuid4().hex[:12], "name": (c.get("function") or {}).get("name", ""),
                  "arguments": (c.get("function") or {}).get("arguments") or {}} for c in msg.get("tool_calls") or []]
        assistant = {"role": "assistant", "content": msg.get("content") or ""}
        if calls:
            assistant["tool_calls"] = [{"id": c["id"], "type": "function",
                                        "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                                       for c in calls]
        return {"text": _strip_think(msg.get("content") or ""), "tool_calls": calls, "assistant": assistant}

    # ---------------------------------------------------------------- OpenAI-compatible
    def _chat_openai(self, messages, tools):
        body: Dict[str, Any] = {"model": self.model, "messages": messages, "temperature": self.temperature}
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        if self.provider == "openrouter":
            headers.update({"HTTP-Referer": "https://github.com/makersradar/stormrider-mcp", "X-Title": "Stormrider"})
        data = _post(self.base + "/chat/completions", body, headers, self.timeout)
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError):
            raise LLMError(f"unexpected response: {str(data)[:300]}") from None
        calls = []
        for c in msg.get("tool_calls") or []:
            fn = c.get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args.strip() else {}
                except json.JSONDecodeError:
                    args = {"_raw": args}
            calls.append({"id": c.get("id") or uuid.uuid4().hex[:12], "name": fn.get("name", ""), "arguments": args})
        assistant = {"role": "assistant", "content": msg.get("content") or ""}
        if calls:
            assistant["tool_calls"] = [{"id": c["id"], "type": "function",
                                        "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                                       for c in calls]
        return {"text": _strip_think(msg.get("content") or ""), "tool_calls": calls, "assistant": assistant}

    # ---------------------------------------------------------------- Anthropic Messages API
    def _chat_anthropic(self, messages, tools):
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        conv: List[Dict[str, Any]] = []
        for m in messages:
            if m["role"] == "system":
                continue
            if m["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                if conv and conv[-1]["role"] == "user" and isinstance(conv[-1]["content"], list):
                    conv[-1]["content"].append(block)
                else:
                    conv.append({"role": "user", "content": [block]})
            elif m["role"] == "assistant":
                blocks: List[Dict[str, Any]] = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": m["content"]})
                for c in m.get("tool_calls") or []:
                    blocks.append({"type": "tool_use", "id": c["id"], "name": c["function"]["name"],
                                   "input": json.loads(c["function"]["arguments"] or "{}")})
                conv.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            else:
                conv.append({"role": "user", "content": m["content"]})
        body: Dict[str, Any] = {"model": self.model, "max_tokens": 2048, "system": system, "messages": conv,
                                "temperature": self.temperature}
        if tools:
            body["tools"] = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                             for t in tools]
        data = _post(self.base + "/messages", body,
                     {"x-api-key": str(self.key), "anthropic-version": "2023-06-01"}, self.timeout)
        text, calls = "", []
        for b in data.get("content") or []:
            if b.get("type") == "text":
                text += b.get("text", "")
            elif b.get("type") == "tool_use":
                calls.append({"id": b["id"], "name": b["name"], "arguments": b.get("input") or {}})
        assistant = {"role": "assistant", "content": text}
        if calls:
            assistant["tool_calls"] = [{"id": c["id"], "type": "function",
                                        "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                                       for c in calls]
        return {"text": text, "tool_calls": calls, "assistant": assistant}


def _strip_think(text: str) -> str:
    """Drop <think>...</think> blocks some local reasoning models emit."""
    while "<think>" in text and "</think>" in text:
        a, b = text.index("<think>"), text.index("</think>") + len("</think>")
        text = text[:a] + text[b:]
    return text.strip()
