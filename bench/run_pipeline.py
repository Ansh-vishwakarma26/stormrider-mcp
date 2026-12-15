"""Bench the combined reflex_vision.find pipeline (vision only: no UIA, since UIA is the ground truth).

    .venv/Scripts/python bench/run_pipeline.py

Compares: MAI-UI alone  vs  OCR -> (VLM + detector snap). OCR is computed once per frame (as the hub
would), and also reported uncached.
"""

from __future__ import annotations

import json
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import reflex_vision as rv  # noqa: E402
from run_bench import PRIVATE, SCENES, hit, load, pct, targets  # noqa: E402


def main():
    print(rv.warmup())
    rows = []
    ocr_ms = []
    for scene in SCENES:
        img, meta = load(scene)
        t = time.perf_counter()
        ocr = rv.engine("ocr")(img)
        ocr_ms.append((time.perf_counter() - t) * 1000)
        for node in targets(meta, 15):
            for mode, use, cache, fm in (("pipeline-fast", "ocr,vlm", ocr, "fast"),
                                         ("pipeline-precise", "ocr,vlm", ocr, "precise")):
                r = rv.find(img, node["name"], use=use, ocr_cache=cache, mode=fm)
                ok = r.get("ok") and hit([r["point"][0] / meta["size"][0], r["point"][1] / meta["size"][1]],
                                         node["bbox"], meta["size"])
                label = f'{node["role"]} #{meta["nodes"].index(node)}' if scene in PRIVATE else node["name"]
                rows.append({"scene": scene, "mode": mode, "target": label, "role": node["role"],
                             "ok": bool(ok), "source": r.get("source"), "conf": r.get("conf"), "ms": r["ms"]})
    summary = {}
    for mode in ("pipeline-fast", "pipeline-precise"):
        rs = [r for r in rows if r["mode"] == mode]
        by_src = defaultdict(list)
        for r in rs:
            by_src[r["source"]].append(r)
        summary[mode] = {
            "accuracy": round(sum(r["ok"] for r in rs) / len(rs), 3), "n": len(rs),
            "p50_ms": pct([r["ms"] for r in rs], 50), "p95_ms": pct([r["ms"] for r in rs], 95),
            "by_source": {s: {"n": len(v), "acc": round(sum(r["ok"] for r in v) / len(v), 3),
                              "p50_ms": pct([r["ms"] for r in v], 50)} for s, v in by_src.items()},
            "by_scene": {sc: round(sum(r["ok"] for r in rs if r["scene"] == sc) /
                                   max(1, sum(1 for r in rs if r["scene"] == sc)), 3) for sc in SCENES},
        }
    # confidence calibration of the pipeline: accuracy above / below conf 0.7
    pr = [r for r in rows if r["mode"] == "pipeline-precise" and r["conf"] is not None]
    for lo, hi in ((0.7, 1.01), (0.0, 0.7)):
        sel = [r for r in pr if lo <= r["conf"] < hi]
        summary.setdefault("calibration", {})[f"conf {lo}-{hi}"] = {
            "n": len(sel), "acc": round(sum(r["ok"] for r in sel) / max(1, len(sel)), 3)}
    summary["ocr_full_frame_ms"] = [round(x, 1) for x in ocr_ms]
    out = HERE / "results" / "pipeline_bench.json"
    out.write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
