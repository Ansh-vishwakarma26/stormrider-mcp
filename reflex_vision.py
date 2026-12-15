"""stormrider-mcp vision — app-agnostic find / read / describe / check on screen images.

Layered so the cheap, exact sources answer first and the model only decides what they can't:

    find(img, "Speichern")
      1. UIA names          (live windows only, exact, ~0 ms if a tree is passed in)
      2. OCR text match     (Windows.Media.Ocr, ~40 ms, exact for visible text)
      3. detector + VLM     (OmniParser icon_detect ~40 ms  ||  MAI-UI-2B point ~110-300 ms,
                             the point is snapped to the detector box that contains it)

Every result: {"ok", "bbox": [x, y, w, h], "point": [x, y], "conf", "source", "ms", "detail"}
in pixel coordinates of the given image. Nothing is written to disk; nothing leaves the machine
(Ollama on 127.0.0.1).

Engines load lazily; a missing engine only removes its layer. Configure via env:
    REFLEX_VLM_MODEL   (default maternion/mai-ui:2b)
    REFLEX_OLLAMA      (default http://127.0.0.1:11434)
    REFLEX_DETECTOR    (path to OmniParser icon_detect model.onnx)
"""

from __future__ import annotations

import base64
import difflib
import io
import json
import math
import os
import re
import threading
import time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from PIL import Image

HERE = Path(__file__).resolve().parent
VLM_MODEL = os.environ.get("REFLEX_VLM_MODEL", "maternion/mai-ui:2b")
OLLAMA = os.environ.get("REFLEX_OLLAMA", "http://127.0.0.1:11434")
_DET_REL = Path("models") / "omniparser" / "icon_detect" / "model.onnx"
# repo checkout first, then the per-user data dir (pip / uvx installs): %LOCALAPPDATA%\stormrider-mcp\models\...
DETECTOR = Path(os.environ.get("REFLEX_DETECTOR") or next(
    (p for p in (HERE / _DET_REL, Path(os.environ.get("LOCALAPPDATA", "")) / "stormrider-mcp" / _DET_REL) if p.is_file()),
    HERE / _DET_REL))

_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="reflex-vision")
_LOCK = threading.Lock()


# ------------------------------------------------------------------ helpers
def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = re.sub(r"\(.*?\)", " ", s)            # drop "(STRG+B)" style hints
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _union(boxes):
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[0] + b[2] for b in boxes)
    y1 = max(b[1] + b[3] for b in boxes)
    return [x0, y0, x1 - x0, y1 - y0]


def _center(b):
    return [b[0] + b[2] / 2, b[1] + b[3] / 2]


def _result(bbox, conf, source, t0, **detail):
    return {"ok": True, "bbox": [round(v) for v in bbox], "point": [round(v) for v in _center(bbox)],
            "conf": round(conf, 3), "source": source, "ms": round((time.perf_counter() - t0) * 1000, 1),
            "detail": detail}


# ------------------------------------------------------------------ OCR (Windows.Media.Ocr)
class Ocr:
    def __init__(self):
        self._busy = threading.Lock()
        from winrt.windows.media.ocr import OcrEngine
        self.engine = OcrEngine.try_create_from_user_profile_languages()
        if self.engine is None:
            raise RuntimeError("no OCR language installed")

    def __call__(self, img: Image.Image) -> Dict[str, Any]:
        import asyncio
        import numpy as np
        from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.storage.streams import DataWriter

        arr = np.asarray(img.convert("RGBA"))[:, :, [2, 1, 0, 3]].copy()
        # Windows OCR is trained on dark-on-light text and misses most light-on-dark UI text (dark mode:
        # "14s auf" instead of the whole calculator) -> invert mostly-dark images; boxes are unaffected.
        if float(arr[:, :, :3].mean()) < 110:
            arr[:, :, :3] = 255 - arr[:, :, :3]
        w = DataWriter()
        w.write_bytes(arr.tobytes())
        sb = SoftwareBitmap.create_copy_from_buffer(w.detach_buffer(), BitmapPixelFormat.BGRA8,
                                                    img.width, img.height, BitmapAlphaMode.PREMULTIPLIED)

        async def run():
            return await self.engine.recognize_async(sb)

        # one OcrEngine allows a single RecognizeAsync at a time ("Another RecognizeAsync operation is already
        # running" when read/find/warmup overlap) -> serialize; a recognition is only ~30-70 ms
        with self._busy:
            res = asyncio.run(run())
        # Windows OCR deskews the page and reports word rects in the deskewed frame. With scattered UI text
        # it often "detects" a few degrees of skew (5.7 deg measured) -> rotate the boxes back around the
        # image centre, otherwise clicks land 30-50 px off.
        ang = math.radians(res.text_angle or 0.0)
        ca, sa = math.cos(ang), math.sin(ang)
        icx, icy = img.width / 2, img.height / 2

        def unskew(r):
            cx, cy = r.x + r.width / 2 - icx, r.y + r.height / 2 - icy
            ux, uy = icx + cx * ca - cy * sa, icy + cx * sa + cy * ca
            return [ux - r.width / 2, uy - r.height / 2, r.width, r.height]

        lines = []
        for ln in res.lines:
            words = [{"text": wd.text, "bbox": unskew(wd.bounding_rect)} for wd in ln.words]
            if words:
                lines.append({"text": ln.text, "bbox": _union([wd["bbox"] for wd in words]), "words": words})
        return {"text": res.text, "lines": lines, "text_angle": res.text_angle}


def _text_in_box(ocr: Dict[str, Any], box, pad: int = 4) -> str:
    """OCR words whose centre lies inside box [x, y, w, h] (+pad), joined."""
    x, y, w, h = box
    out = []
    for ln in ocr["lines"]:
        for wd in ln["words"]:
            wx, wy, ww, wh = wd["bbox"]
            cx, cy = wx + ww / 2, wy + wh / 2
            if x - pad <= cx <= x + w + pad and y - pad <= cy <= y + h + pad:
                out.append(wd["text"])
    return " ".join(out)


def ocr_match(ocr: Dict[str, Any], query: str, min_score: float = 0.86):
    """Best OCR span (1..n consecutive words) for the query. Returns (bbox, score) or (None, 0)."""
    q = _norm(query)
    if not q:
        return None, 0.0
    nq = len(q.split())
    best, best_s = None, 0.0
    for ln in ocr["lines"]:
        ws = ln["words"]
        for n in range(max(1, nq - 1), nq + 2):
            for i in range(0, len(ws) - n + 1):
                span = ws[i:i + n]
                t = _norm(" ".join(w["text"] for w in span))
                if not t:
                    continue
                s = difflib.SequenceMatcher(None, q, t).ratio()
                if s > best_s:
                    best, best_s = _union([w["bbox"] for w in span]), s
    return (best, best_s) if best_s >= min_score else (None, best_s)


# ------------------------------------------------------------------ UI element detector (OmniParser, ONNX)
class Detector:
    def __init__(self, path: Path = DETECTOR, imgsz: int = 1280):
        if not Path(path).is_file():
            raise FileNotFoundError("optional icon detector not installed: run `stormrider setup` "
                                    "(or set REFLEX_DETECTOR to an OmniParser icon_detect model.onnx)")
        import onnxruntime as ort
        self.sess = ort.InferenceSession(str(path), providers=[p for p in ("DmlExecutionProvider", "CUDAExecutionProvider") if p in ort.get_available_providers()] + [
                                                               "CPUExecutionProvider"])
        self.provider = self.sess.get_providers()[0]
        self.inp = self.sess.get_inputs()[0].name
        self.imgsz = imgsz

    def __call__(self, img: Image.Image, conf: float = 0.05, iou: float = 0.5) -> List[List[float]]:
        import cv2
        import numpy as np
        W, H = img.size
        s = self.imgsz / max(W, H)
        nw, nh = int(round(W * s)), int(round(H * s))
        canvas = np.full((self.imgsz, self.imgsz, 3), 114, np.uint8)
        canvas[:nh, :nw] = np.asarray(img.convert("RGB").resize((nw, nh), Image.BILINEAR))
        x = canvas.transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        out = self.sess.run(None, {self.inp: x})[0][0].T
        out = out[out[:, 4] >= conf]
        boxes = np.stack([out[:, 0] - out[:, 2] / 2, out[:, 1] - out[:, 3] / 2, out[:, 2], out[:, 3]], 1) / s
        keep = cv2.dnn.NMSBoxes(boxes.tolist(), out[:, 4].tolist(), conf, iou)
        keep = np.array(keep).reshape(-1) if len(keep) else []
        return [[*map(float, boxes[i]), float(out[i, 4])] for i in keep]


def snap(point, boxes, max_dist: float = 24.0):
    """Smallest detector box containing the point, else the nearest box within max_dist."""
    px, py = point
    inside = [b for b in boxes if b[0] <= px <= b[0] + b[2] and b[1] <= py <= b[1] + b[3]]
    if inside:
        return min(inside, key=lambda b: b[2] * b[3]), True
    best, bd = None, max_dist
    for b in boxes:
        dx = max(b[0] - px, 0, px - (b[0] + b[2]))
        dy = max(b[1] - py, 0, py - (b[1] + b[3]))
        d = (dx * dx + dy * dy) ** 0.5
        if d < bd:
            best, bd = b, d
    return best, False


# ------------------------------------------------------------------ small VLM via Ollama
MAI_GROUNDING_SYS = (  # verbatim from Tongyi-MAI/MAI-UI src/prompt.py (Apache-2.0), answer-only variant
    "You are a GUI grounding agent. \n## Task\nGiven a screenshot and the user's grounding instruction. Your task "
    "is to accurately locate a UI element based on the user's instructions.\nFirst, you should carefully examine "
    "the screenshot and analyze the user's instructions,  translate the user's instruction into a effective "
    "reasoning process, and then provide the final coordinate.\n## Output Format\nReturn only a [x,y] format "
    "coordinate within <answer></answer> XML tags:\n<answer>\n{\"coordinate\": [x,y]}\n</answer>")

_PAIR = re.compile(r"\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]")


def _b64(img: Image.Image, max_side: Optional[int]) -> str:
    if max_side and max(img.size) > max_side:
        img = img.copy()
        img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


class Vlm:
    def __init__(self, model: str = VLM_MODEL, base: str = OLLAMA, max_side: Optional[int] = 1280):
        self.model, self.base, self.max_side = model, base, max_side
        self.zoom_side = int(os.environ.get("REFLEX_ZOOM_SIDE", 768))

    def chat(self, messages, num_predict=64, timeout=30.0) -> Dict[str, Any]:
        body = {"model": self.model, "messages": messages, "stream": False, "keep_alive": "30m", "think": False,
                "options": {"temperature": 0, "top_p": 1.0, "seed": 42, "num_predict": num_predict,
                            "num_ctx": int(os.environ.get("REFLEX_VLM_CTX", "8192"))}}  # Ollama may default to 128k = 17 GB VRAM
        req = urllib.request.Request(self.base + "/api/chat", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        r = json.load(urllib.request.urlopen(req, timeout=timeout))
        return {"text": r.get("message", {}).get("content", ""), "prompt_tokens": r.get("prompt_eval_count")}

    def _point_once(self, img: Image.Image, instruction: str):
        r = self.chat([{"role": "system", "content": MAI_GROUNDING_SYS},
                       {"role": "user", "content": instruction + "\n", "images": [_b64(img, self.max_side)]}], 48)
        m = re.search(r"<answer>(.*?)</answer>", r["text"], re.S)
        pairs = _PAIR.findall(m.group(1) if m else r["text"])
        if not pairs:
            return None
        x, y = map(float, pairs[-1])
        return [x / 999.0 * img.width, y / 999.0 * img.height]

    def point(self, img: Image.Image, instruction: str, zoom: float = 0.0, first=None):
        """Point for the instruction. zoom>0: second pass on a crop (zoom * image size) around the first
        guess (or `first`, if already known), upscaled - fixes off-by-one-icon errors on small targets."""
        p = first if first is not None else self._point_once(img, instruction)
        if p is None or zoom <= 0:
            return p
        W, H = img.size
        cw, ch = max(160, int(W * zoom)), max(120, int(H * zoom))
        x0 = int(min(max(0, p[0] - cw / 2), W - cw))
        y0 = int(min(max(0, p[1] - ch / 2), H - ch))
        crop = img.crop((x0, y0, x0 + cw, y0 + ch))
        scale = min(4.0, self.zoom_side / max(cw, ch))
        crop = crop.resize((int(cw * scale), int(ch * scale)), Image.LANCZOS)
        q = self._point_once(crop, instruction)
        if q is None:
            return p
        return [x0 + q[0] / scale, y0 + q[1] / scale]

    def ask(self, img: Image.Image, question: str, num_predict: int = 200) -> str:
        return self.chat([{"role": "user", "content": question, "images": [_b64(img, self.max_side)]}],
                         num_predict)["text"].strip()


# ------------------------------------------------------------------ engine registry
_ENGINES: Dict[str, Any] = {}


def engine(name: str):
    with _LOCK:
        if name not in _ENGINES:
            try:
                _ENGINES[name] = {"ocr": Ocr, "det": Detector, "vlm": Vlm}[name]()
            except Exception as e:  # layer unavailable -> skipped
                _ENGINES[name] = e
        e = _ENGINES[name]
    return None if isinstance(e, Exception) else e


def status() -> Dict[str, Any]:
    out = {}
    for n in ("ocr", "det", "vlm"):
        e = engine(n)
        out[n] = "ok" if e else f"unavailable: {_ENGINES.get(n)}"
    det = engine("det")
    if det:
        out["det_provider"] = det.provider
    out["vlm_model"] = VLM_MODEL
    return out


# ------------------------------------------------------------------ public API
def find(img: Image.Image, query: str, uia_nodes: Optional[List[Dict[str, Any]]] = None,
         use: str = "uia,ocr,vlm", ocr_cache: Optional[Dict[str, Any]] = None,
         mode: str = "precise") -> Dict[str, Any]:
    """Locate a UI element/text/object described by `query` in `img`.

    uia_nodes: optional [{"name", "role", "bbox"}] in image coordinates (from reflex_tree), checked first.
    use:       comma list of layers to try (uia, ocr, vlm).
    mode:      "fast" (one VLM pass, ~140 ms) or "precise" (+ zoom pass, ~430 ms, far fewer off-by-one-icon misses).
    """
    t0 = time.perf_counter()
    layers = set(use.split(","))
    q = _norm(query)

    if "uia" in layers and uia_nodes:
        best, bs = None, 0.0
        for n in uia_nodes:
            s = difflib.SequenceMatcher(None, q, _norm(n.get("name", ""))).ratio()
            if s > bs:
                best, bs = n, s
        if best and bs >= 0.9:
            return _result(best["bbox"], bs, "uia", t0, role=best.get("role"), name=best.get("name"))

    # start the slow layer right away so it overlaps with OCR
    vlm_f = det_f = None
    if "vlm" in layers and engine("vlm"):
        vlm_f = _POOL.submit(engine("vlm").point, img, query)
        if engine("det"):
            det_f = _POOL.submit(engine("det"), img)

    ocr = None
    if "ocr" in layers and engine("ocr"):
        ocr = ocr_cache if ocr_cache is not None else engine("ocr")(img)
        bbox, s = ocr_match(ocr, query)
        if bbox:
            # the VLM keeps running in the pool; its result is simply dropped
            return _result(bbox, s, "ocr", t0, text_score=round(s, 3))

    if vlm_f:
        try:
            p = vlm_f.result(timeout=30)
        except Exception as e:
            return {"ok": False, "error": f"vlm: {e}", "ms": round((time.perf_counter() - t0) * 1000, 1)}
        if p is None:
            return {"ok": False, "error": "vlm gave no point", "ms": round((time.perf_counter() - t0) * 1000, 1)}
        first = None
        if mode == "precise":
            # second pass on a zoomed crop around the first guess (53 % -> ~72 % on the bench, ~+280 ms)
            first = p
            p = engine("vlm").point(img, query, zoom=0.3, first=first) or first
        boxes = det_f.result(timeout=10) if det_f else []
        box, inside = snap(p, boxes) if boxes else (None, False)
        moved = None if first is None else round(((p[0] - first[0]) ** 2 + (p[1] - first[1]) ** 2) ** 0.5)
        conf = 0.75 if inside else 0.55 if box else 0.4
        if moved is not None and moved > 30:
            conf -= 0.15  # the zoom pass disagreed with the first guess
        extra = {"vlm_point": [round(v) for v in p], "mode": mode}
        if moved is not None:
            extra["zoom_moved_px"] = moved
        # Text cross-check: if the chosen spot carries text that is only a near-miss of the query
        # ("Speichern" for "Nicht speichern", "Save" for "Don't save"), it is very likely the wrong
        # button. Push it below the act gate instead of clicking it.
        if ocr is not None:
            bx = box[:4] if box else [p[0] - 8, p[1] - 8, 16, 16]
            seen = _text_in_box(ocr, bx)
            if seen:
                extra["box_text"] = seen[:60]
                t = _norm(seen)
                s = difflib.SequenceMatcher(None, q, t).ratio()
                if s < 0.8 and t and (t in q or q in t):
                    conf = min(conf, 0.3)
                    extra["text_mismatch"] = round(s, 2)
        if box:
            return _result(box[:4], conf, "vlm+det", t0, snapped_inside=inside, **extra)
        return _result([p[0] - 8, p[1] - 8, 16, 16], conf, "vlm", t0, **extra)

    return {"ok": False, "error": "not found", "ms": round((time.perf_counter() - t0) * 1000, 1)}


def read(img: Image.Image, region: Optional[List[int]] = None) -> Dict[str, Any]:
    """OCR text (optionally of a region [x, y, w, h]) with line boxes."""
    t0 = time.perf_counter()
    if region:
        x, y, w, h = region
        img = img.crop((x, y, x + w, y + h))
    o = engine("ocr")
    if not o:
        return {"ok": False, "error": "ocr unavailable"}
    r = o(img)
    off = region[:2] if region else [0, 0]
    lines = [{"text": ln["text"], "bbox": [ln["bbox"][0] + off[0], ln["bbox"][1] + off[1], *ln["bbox"][2:]]}
             for ln in r["lines"]]
    return {"ok": True, "text": r["text"], "lines": lines, "ms": round((time.perf_counter() - t0) * 1000, 1)}


def describe(img: Image.Image, question: str = "Beschreibe kurz, was zu sehen ist (Inhalt, Text wörtlich).",
             region: Optional[List[int]] = None) -> Dict[str, Any]:
    t0 = time.perf_counter()
    if region:
        x, y, w, h = region
        img = img.crop((x, y, x + w, y + h))
    v = engine("vlm")
    if not v:
        return {"ok": False, "error": "vlm unavailable"}
    return {"ok": True, "text": v.ask(img, question), "ms": round((time.perf_counter() - t0) * 1000, 1)}


def check(img: Image.Image, statement: str, region: Optional[List[int]] = None) -> Dict[str, Any]:
    """Yes/no verification, e.g. check(img, 'Ein Speichern-Dialog ist offen')."""
    t0 = time.perf_counter()
    if region:
        x, y, w, h = region
        img = img.crop((x, y, x + w, y + h))
    v = engine("vlm")
    if not v:
        return {"ok": False, "error": "vlm unavailable"}
    asked = _match_number_format(img, statement)
    txt = v.ask(img, f"Stimmt diese Aussage über den Bildschirm? \"{asked}\" Antworte nur mit ja oder nein.",
                num_predict=4).lower()
    ans = True if txt.startswith(("ja", "yes")) else False if txt.startswith(("nein", "no")) else None
    res = {"ok": ans is not None, "answer": ans, "raw": txt, "ms": round((time.perf_counter() - t0) * 1000, 1)}
    if asked != statement:
        res["asked"] = asked
    return res


_NUM = re.compile(r"\d[\d.,'\u202f\u00a0 ]*\d|\d")


def _match_number_format(img: Image.Image, statement: str) -> str:
    """'shows 1081' vs a German display '1.081': rewrite numbers in the statement to the way OCR sees them on
    screen (same digits, different grouping), so the yes/no check judges content, not number formatting."""
    nums = [m.group(0) for m in _NUM.finditer(statement) if len(re.sub(r"\D", "", m.group(0))) >= 4]
    if not nums or not engine("ocr"):
        return statement
    try:
        screen = [ln.get("text", "") for ln in (engine("ocr")(img).get("lines") or [])]
    except Exception:
        return statement
    out = statement
    for n in nums:
        digits = re.sub(r"\D", "", n)
        for tok in screen:
            for m in _NUM.finditer(tok):
                if m.group(0) != n and re.sub(r"\D", "", m.group(0)) == digits and not re.search(r"[.,]\d{1,2}$", m.group(0)):
                    out = out.replace(n, m.group(0))
                    break
    return out


def warmup() -> Dict[str, Any]:
    """Load all engines and run one tiny pass each (first DirectML/Ollama call is slow)."""
    t0 = time.perf_counter()
    img = Image.new("RGB", (640, 400), "white")
    if engine("ocr"):
        engine("ocr")(img)
    if engine("det"):
        engine("det")(img)
    if engine("vlm"):
        try:
            engine("vlm").ask(img, "ok?", num_predict=1)
        except Exception:
            pass
    return {**status(), "ms": round((time.perf_counter() - t0) * 1000, 1)}
