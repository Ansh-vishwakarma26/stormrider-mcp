"""Vision bench: latency + accuracy of OCR, UI detector and small VLMs on real screenshots.

    .venv/Scripts/python bench/capture_gt.py      # once, makes bench/data/*.png + *.json
    .venv/Scripts/python bench/run_bench.py [--quick]

Writes bench/results/vision_bench.json and prints a summary table.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import vlm  # noqa: E402

DATA = HERE / "data"
RESULTS = HERE / "results"
DETECTOR = HERE.parent / "models" / "omniparser" / "icon_detect" / "model.onnx"
SCENES = ["notepad", "paint", "explorer", "calculator", "browser", "filedialog"]
# scenes that show the user's own files/folders: target names are not written to result files
PRIVATE = {"explorer", "filedialog"}
CLICKABLE = {"Button", "RadioButton", "MenuItem", "TabItem", "ListItem", "SplitButton", "CheckBox",
             "TreeItem", "Hyperlink"}
MAI = "maternion/mai-ui:2b"
QWEN = "qwen3-vl:8b"


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    k = min(len(xs) - 1, max(0, int(round(p / 100 * (len(xs) - 1)))))
    return round(xs[k], 1)


def load(scene):
    meta = json.loads((DATA / f"{scene}.json").read_text(encoding="utf-8"))
    return Image.open(DATA / f"{scene}.png").convert("RGB"), meta


def targets(meta, n):
    """Named, unambiguous clickable elements (name occurs once), small enough to be a real target."""
    W, H = meta["size"]
    names = {}
    for node in meta["nodes"]:
        names.setdefault(node["name"], []).append(node)
    out = []
    for node in meta["nodes"]:
        x, y, w, h = node["bbox"]
        if (node["role"] in CLICKABLE and node["name"] and len(names[node["name"]]) == 1
                and w * h < 0.05 * W * H and "Button" != node["name"] and "BreadcrumbBar" not in node["name"]):
            out.append(node)
    if len(out) <= n:
        return out
    return [out[round(i * (len(out) - 1) / (n - 1))] for i in range(n)]  # spread over the whole window


def hit(point_norm, bbox, size, tol=4):
    if point_norm is None:
        return False
    px, py = point_norm[0] * size[0], point_norm[1] * size[1]
    x, y, w, h = bbox
    return x - tol <= px <= x + w + tol and y - tol <= py <= y + h + tol


# ---------------------------------------------------------------- Windows OCR
def ocr_bench(img: Image.Image, runs=5):
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap, BitmapAlphaMode
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    engine = OcrEngine.try_create_from_user_profile_languages()

    def to_sbmp(im):
        rgba = im.convert("RGBA")
        b, g, r, a = None, None, None, None
        arr = np.asarray(rgba)[:, :, [2, 1, 0, 3]].copy()  # BGRA
        w = DataWriter()
        w.write_bytes(arr.tobytes())
        buf = w.detach_buffer()
        return SoftwareBitmap.create_copy_from_buffer(buf, BitmapPixelFormat.BGRA8, im.width, im.height,
                                                      BitmapAlphaMode.PREMULTIPLIED)

    async def once(sb):
        return await engine.recognize_async(sb)

    times, text, lines = [], "", []
    for _ in range(runs):
        t = time.perf_counter()
        sb = to_sbmp(img)
        res = asyncio.run(once(sb))
        times.append((time.perf_counter() - t) * 1000)
        text = res.text
        lines = []
        for ln in res.lines:
            words = list(ln.words)
            if words:
                x0 = min(w.bounding_rect.x for w in words)
                y0 = min(w.bounding_rect.y for w in words)
                x1 = max(w.bounding_rect.x + w.bounding_rect.width for w in words)
                y1 = max(w.bounding_rect.y + w.bounding_rect.height for w in words)
                lines.append({"text": ln.text, "bbox": [round(x0), round(y0), round(x1 - x0), round(y1 - y0)]})
    return {"p50_ms": pct(times, 50), "p95_ms": pct(times, 95), "text": text, "lines": lines,
            "max_side": OcrEngine.max_image_dimension}


def word_recall(found: str, expected: str):
    exp = [w.strip(".,:") for w in expected.split() if len(w.strip(".,:")) >= 3]
    f = found.lower()
    hits = [w for w in exp if w.lower() in f]
    return round(len(hits) / max(1, len(exp)), 3), [w for w in exp if w.lower() not in f]


# ---------------------------------------------------------------- UI detector (OmniParser icon_detect, ONNX)
class Detector:
    def __init__(self, path=DETECTOR, imgsz=1280):
        import onnxruntime as ort
        self.sess = ort.InferenceSession(str(path), providers=["DmlExecutionProvider", "CPUExecutionProvider"])
        self.provider = self.sess.get_providers()[0]
        self.inp = self.sess.get_inputs()[0].name
        self.imgsz = imgsz

    def __call__(self, img: Image.Image, conf=0.05, iou=0.5):
        import cv2
        W, H = img.size
        s = self.imgsz / max(W, H)
        nw, nh = int(round(W * s)), int(round(H * s))
        canvas = np.full((self.imgsz, self.imgsz, 3), 114, np.uint8)
        canvas[:nh, :nw] = np.asarray(img.resize((nw, nh), Image.BILINEAR))
        x = canvas.transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        out = self.sess.run(None, {self.inp: x})[0][0]  # (5, N): cx, cy, w, h, score
        out = out.T
        out = out[out[:, 4] >= conf]
        boxes = np.stack([out[:, 0] - out[:, 2] / 2, out[:, 1] - out[:, 3] / 2, out[:, 2], out[:, 3]], 1) / s
        keep = cv2.dnn.NMSBoxes(boxes.tolist(), out[:, 4].tolist(), conf, iou)
        keep = np.array(keep).reshape(-1) if len(keep) else np.array([], int)
        return [[*map(float, boxes[i]), float(out[i, 4])] for i in keep]


def det_recall(dets, nodes, size):
    """Fraction of GT clickables whose centre lies in some detection box."""
    if not nodes:
        return None
    n_hit = 0
    for node in nodes:
        x, y, w, h = node["bbox"]
        cx, cy = x + w / 2, y + h / 2
        if any(bx <= cx <= bx + bw and by <= cy <= by + bh for bx, by, bw, bh, _ in dets):
            n_hit += 1
    return round(n_hit / len(nodes), 3)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="fewer targets")
    ap.add_argument("--skip", default="", help="comma list: ocr,det,mai,mai_think,qwen,describe")
    args = ap.parse_args()
    skip = set(filter(None, args.skip.split(",")))
    n_targets = 6 if args.quick else 15
    RESULTS.mkdir(exist_ok=True)
    report = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "scenes": {}, "grounding": {}, "describe": {}}

    det = None if "det" in skip else Detector()
    for scene in SCENES:
        img, meta = load(scene)
        sc = {"size": meta["size"]}
        if "ocr" not in skip:
            o = ocr_bench(img)
            sc["ocr"] = {k: o[k] for k in ("p50_ms", "p95_ms", "max_side")}
            sc["ocr"]["n_lines"] = len(o["lines"])
            if meta.get("text"):
                sc["ocr"]["recall"], sc["ocr"]["missed"] = word_recall(o["text"], meta["text"])
            if scene == "paint":
                sc["ocr"]["recall_REFLEX42"], _ = word_recall(o["text"], "REFLEX 42")
            sc["ocr"]["sample"] = o["text"][:300]
        if det:
            for _ in range(3):
                det(img)  # warm-up (DirectML compiles on first run)
            ts, dets = [], []
            for _ in range(10):
                t = time.perf_counter()
                dets = det(img)
                ts.append((time.perf_counter() - t) * 1000)
            clickables = [n for n in meta["nodes"] if n["role"] in CLICKABLE and n["name"]]
            sc["detector"] = {"provider": det.provider, "p50_ms": pct(ts, 50), "p95_ms": pct(ts, 95),
                              "n_boxes": len(dets), "recall_clickables": det_recall(dets, clickables, meta["size"])}
        report["scenes"][scene] = sc
        print(scene, json.dumps(sc, ensure_ascii=False)[:400])

    # grounding: per model config, per scene, cold (first query on new image) vs warm (same image, new query)
    configs = []
    if "mai" not in skip:
        configs += [("mai-ui-2b", lambda im, q, ms: vlm.ground_mai(MAI, im, q, think=False, max_side=ms), None),
                    ("mai-ui-2b@1024", lambda im, q, ms: vlm.ground_mai(MAI, im, q, think=False, max_side=ms), 1024)]
    if "mai_think" not in skip:
        configs += [("mai-ui-2b+think", lambda im, q, ms: vlm.ground_mai(MAI, im, q, think=True, max_side=ms), None)]
    if "qwen" not in skip:
        configs += [("qwen3-vl-8b", lambda im, q, ms: vlm.ground_qwen(QWEN, im, q, max_side=ms), None)]

    for name, fn, max_side in configs:
        fn(load("notepad")[0], "Datei", max_side)  # load model
        cold, warm, hits, total, fails = [], [], 0, 0, []
        for scene in SCENES:
            img, meta = load(scene)
            for i, node in enumerate(targets(meta, n_targets)):
                q = f'{node["name"]}'
                r = fn(img, q, max_side)
                (cold if i == 0 else warm).append(r["ms"])
                ok = hit(r["point_norm"], node["bbox"], meta["size"])
                hits += ok
                total += 1
                if not ok:
                    fails.append({"scene": scene, "target": node["name"], "role": node["role"],
                                  "bbox": node["bbox"], "pred_norm": r["point_norm"], "raw": r["text"][-80:]})
        report["grounding"][name] = {
            "accuracy": round(hits / max(1, total), 3), "n": total,
            "cold_ms": [round(x) for x in cold], "warm_p50_ms": pct(warm, 50), "warm_p95_ms": pct(warm, 95),
            "fails": fails[:12],
        }
        print(name, {k: v for k, v in report["grounding"][name].items() if k != "fails"})

    if "describe" not in skip:
        img, meta = load("paint")
        canvas = img.crop((190, 255, 1395, 945))  # just the picture area
        q = ("Beschreibe kurz und präzise, was auf dem Bild zu sehen ist: Formen, Farben, Positionen "
             "und jeden Text wörtlich. Maximal 3 Sätze.")
        for model in [m for m, k in ((MAI, "mai"), (QWEN, "qwen")) if k not in skip]:
            vlm.describe(model, canvas, "Hi", num_predict=4)
            r = vlm.describe(model, canvas, q)
            t = r["text"].lower()
            checks = {k: any(w in t for w in ws) for k, ws in {
                "rot+kreis": ["rot", "red"], "blau+quadrat": ["blau", "blue"],
                "grün+dreieck": ["grün", "green"], "REFLEX 42": ["reflex 42"]}.items()}
            report["describe"][model] = {"ms": r["ms"], "prompt_ms": r["prompt_ms"], "gen_tokens": r["gen_tokens"],
                                         "checks": checks, "text": r["text"]}
            print(model, r["ms"], checks)

    out = RESULTS / "vision_bench.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print("->", out)


if __name__ == "__main__":
    main()
