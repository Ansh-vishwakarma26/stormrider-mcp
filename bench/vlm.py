"""Small Ollama client for the vision bench (grounding + describe)."""
from __future__ import annotations
import base64, io, json, re, time, urllib.request
from PIL import Image

OLLAMA = "http://127.0.0.1:11434/api/chat"

MAI_GROUNDING_SYS = """You are a GUI grounding agent. 
## Task
Given a screenshot and the user's grounding instruction. Your task is to accurately locate a UI element based on the user's instructions.
First, you should carefully examine the screenshot and analyze the user's instructions,  translate the user's instruction into a effective reasoning process, and then provide the final coordinate.
## Output Format
Return a json object with a reasoning process in <grounding_think></grounding_think> tags, a [x,y] format coordinate within <answer></answer> XML tags:
<grounding_think>...</grounding_think>
<answer>
{"coordinate": [x,y]}
</answer>"""  # verbatim from Tongyi-MAI/MAI-UI src/prompt.py (Apache-2.0)


def b64(img: Image.Image, max_side: int | None = None) -> str:
    if max_side and max(img.size) > max_side:
        img = img.copy()
        img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


def chat(model: str, messages: list, num_predict: int = 256, timeout: float = 120) -> dict:
    body = {"model": model, "messages": messages, "stream": False, "keep_alive": "30m", "think": False,
            "options": {"temperature": 0, "top_p": 1.0, "seed": 42, "num_predict": num_predict}}
    t = time.perf_counter()
    req = urllib.request.Request(OLLAMA, json.dumps(body).encode(), {"Content-Type": "application/json"})
    r = json.load(urllib.request.urlopen(req, timeout=timeout))
    return {
        "ms": round((time.perf_counter() - t) * 1000, 1),
        "text": r.get("message", {}).get("content", ""),
        "prompt_tokens": r.get("prompt_eval_count"),
        "prompt_ms": round(r.get("prompt_eval_duration", 0) / 1e6, 1),
        "gen_tokens": r.get("eval_count"),
        "gen_ms": round(r.get("eval_duration", 0) / 1e6, 1),
    }


_NUM_PAIR = re.compile(r"\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]")


def parse_point(text: str):
    """Return the last [x, y] pair (answer tag preferred), raw model units."""
    m = re.search(r"<answer>(.*?)</answer>", text, re.S)
    src = m.group(1) if m else text
    pairs = _NUM_PAIR.findall(src) or _NUM_PAIR.findall(text)
    if not pairs:
        return None
    x, y = pairs[-1]
    return float(x), float(y)


def ground_mai(model: str, img: Image.Image, instruction: str, think: bool = True, max_side=None):
    sys_prompt = MAI_GROUNDING_SYS
    if not think:
        sys_prompt = sys_prompt.replace(
            "Return a json object with a reasoning process in <grounding_think></grounding_think> tags, a [x,y]",
            "Return only a [x,y]").replace("<grounding_think>...</grounding_think>\n", "")
    msgs = [{"role": "system", "content": sys_prompt},
            {"role": "user", "content": instruction + "\n", "images": [b64(img, max_side)]}]
    r = chat(model, msgs, num_predict=512 if think else 48)
    p = parse_point(r["text"])
    r["point_norm"] = None if p is None else (p[0] / 999.0, p[1] / 999.0)
    return r


def ground_qwen(model: str, img: Image.Image, instruction: str, max_side=None):
    """Qwen3-VL native grounding: relative 0..1000 coordinates."""
    msgs = [{"role": "user", "content":
             f'Locate the UI element: "{instruction}". Answer only with its center point as JSON '
             '{"point_2d": [x, y]} using coordinates normalized to 0-1000.',
             "images": [b64(img, max_side)]}]
    r = chat(model, msgs, num_predict=64)
    p = parse_point(r["text"])
    r["point_norm"] = None if p is None else (p[0] / 1000.0, p[1] / 1000.0)
    return r


def describe(model: str, img: Image.Image, question: str, max_side=None, num_predict=200):
    msgs = [{"role": "user", "content": question, "images": [b64(img, max_side)]}]
    return chat(model, msgs, num_predict=num_predict)
