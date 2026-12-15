# Vision bench – results (2026-12-15, RTX 4090, Windows 11, 3840×2160)

Scenes: Notepad, Paint (with a synthetic test picture), Explorer – window 1586×993, ground truth from UI Automation
(`bench/capture_gt.py`). Run: `.venv/Scripts/python bench/run_bench.py`. Raw numbers in `bench/results/*.json`.

## Fast layer (every frame possible)

| Component | Latency p50 / p95 | Quality |
|---|---|---|
| Windows OCR (`Windows.Media.Ocr`, built in) | 32–63 ms / 40–67 ms | 100 % of the words in Notepad, "REFLEX 42" in the picture found |
| OmniParser v2 `icon_detect` (ONNX, DirectML, 1280 px) | 36–42 ms / 38–45 ms | finds 96 % (Notepad) / 99 % (Paint) of the UIA buttons; Explorer 49 % (list rows are text → OCR covers them) |

## Small VLM (on demand)

| Model | Grounding accuracy (45 targets) | Latency new image | Latency same image, new question |
|---|---|---|---|
| MAI-UI-2B (Ollama `maternion/mai-ui:2b`, Q8) | 51 % | 110–310 ms | **114 ms** p50 / 173 ms p95 |
| MAI-UI-2B, image ≤1024 px | 51 % | 110–270 ms | 114 ms / 127 ms |
| MAI-UI-2B + reasoning | 51 % | 220–420 ms | 231 ms / 250 ms |
| Qwen3-VL-8B (Ollama `qwen3-vl:8b`) | not measured* | 1200–1970 ms | 1227 ms |

\* The Ollama tag is the thinking variant: it always reasons first (ignores `think:false`), so the short answer
budget ran out before the coordinate. Too slow for the loop anyway.

Image understanding (Paint picture, "describe shapes, colours, positions, text"):

| Model | Time | red circle | blue square | green triangle | text "REFLEX 42" |
|---|---|---|---|---|---|
| MAI-UI-2B | **0.29 s** | ✓ | ✓ | ✓ | ✓ |
| Qwen3-VL-8B | 3.99 s | ✓ | ✓ | ✓ | ✗ |

Grounding misses of MAI-UI-2B are mostly icon-only buttons queried by their German tooltip name
("Wiederholen", "Spiegeln", "Farbwähler") – e.g. it clicks the zoom-out magnifier for "Lupe". The 73.5 %
ScreenSpot-Pro quoted on the Ollama page is for the larger MAI-UI models, not the 2B.

## Takeaways

1. Text targets: OCR (≈40 ms) beats every VLM. Find "Datei", "Speichern", list rows by OCR, not by a model.
2. Icon targets: detector boxes (≈40 ms) + UIA names cover most buttons; the VLM only picks among candidates.
3. MAI-UI-2B is the right small model: ≈0.1 s per question once the frame is encoded, good at describing
   pictures and reading text. Use it to choose/verify, not as the only locator (51 % alone).
4. Qwen3-VL-8B (thinking tag) is out for real time.

## Controller prototype (`bench/controller.py`)

Draws a house + sun in Paint via `SendInput` at 120 Hz with user-takeover (cursor deviates > 12 px) and
double-check pre-flight (Paint in foreground, canvas visibly blank – otherwise no input is sent).
Not yet verified: the first run happened while a full-screen image covered the desktop, so the strokes
did not land in Paint (timing of that run: 102 Hz achieved, p50 gap 8.3 ms, p99 58 ms). The pre-flight
guard was added after that run and blocks input in that situation (checked). Needs a run with the user at the PC.

## Combined pipeline `reflex_vision.find` (`bench/run_pipeline.py`, same 45 targets, vision only)

| Mode | Accuracy | p50 / p95 | Notes |
|---|---|---|---|
| MAI-UI only, one pass | 49 % | 173 / 408 ms | |
| pipeline fast (OCR → VLM + detector snap) | 51 % | 169 / 182 ms | OCR answers text targets in ~2 ms (frame already OCR'd) |
| MAI-UI, two-pass zoom | 69 % | 276 / 309 ms | 2nd pass on a crop around the 1st guess fixes off-by-one-icon misses |
| **pipeline precise** (default) | **69 %** | **269 / 298 ms** | conf ≥ 0.7 → **85 % correct** (60 % of queries); conf < 0.7 → 44 % → verify / ask |

Most remaining misses: icon-only buttons queried by German tooltip names in Paint (60 %) and Explorer (60 %).
Query wording matters (English name / visual description helped 0→2 of 10 hard Paint icons) - the planner
should describe icons visually.

Bug found and fixed on the way: Windows OCR deskews and reports word boxes in the deskewed frame. With
scattered UI text it estimated 1.9–5.7° skew → boxes 20–50 px off. `reflex_vision.Ocr` now rotates them back
(`text_angle`), verified to ±1 px.

## Closed loop see → act (`bench/motor_test.py`, own test window, 120 Hz `reflex_motor`)

| Test | Result |
|---|---|
| find + click 10 targets (6 text, 4 icon-only shapes) | **10/10 hits**; find 0.3–1 ms (OCR, cached frame) / 280–400 ms (VLM); move + click 200–300 ms |
| find + drag box into drop zone | in zone ✓ (find 372 ms, drag 1.46 s) |
| track a moving dot with live vision (colour tracker, 17 fps grabs) | error p50 **4.2 px**, p95 20.6 px |
| takeover (cursor moved away mid-move) | detected after **6.5 ms**, button released, input stopped |
| motor timing | 637 ticks, 18 % late (> ½ tick), max gap 74 ms – Python + the grab thread share the GIL; a native/separate-process motor would fix it |

## Update: 6 app types, 90 targets (`run_pipeline.py`, targets spread over the whole window)

| Scene (UI tech) | precise | fast |
|---|---|---|
| Notepad (WinUI) | 87 % | 73 % |
| Paint (WinUI, icon ribbon) | 60 % | 27 % |
| Explorer (Win32/XAML) | 80 % | 73 % |
| Calculator (UWP) | 80 % | 80 % |
| Browser (Chrome, web content via UIA) | 80 % | 80 % |
| File-open dialog (Win32) | 80 % | 80 % |
| **all** | **78 %**, p50 324 ms / p95 415 ms | 69 %, p50 188 ms |

Calibration (precise): conf ≥ 0.7 → 84 % correct (73 of 90 queries); conf < 0.7 → 53 %.
OCR answers 20/90 targets in ~2 ms (90 % correct). Explorer/file-dialog target names are redacted in the result
files (they show the user's folders). Settings scene skipped (the Settings window was already open).
Edge is not used: a fresh Edge profile signs itself into the Windows Microsoft account – Chrome with a throwaway
profile (deleted afterwards) is used instead.

## Update: motor jitter (`motor_jitter.py`, 2 s circle at 120 Hz)

| Condition | p50 | p99 | max | late |
|---|---|---|---|---|
| motor alone | 8.33 ms | 8.34 ms | 8.58 ms | 0 % |
| + time-critical priority | 8.33 | 8.33 | 8.34 | 0 % |
| + screen-grab thread, same process | 7.46 | 91 | 97 | 24 % |
| + grab thread + priority | 7.5 | 90 | 99 | 25 % |
| **motor in own process** + grabs in parent | **8.33** | **8.34** | **8.35** | **0 %** |

Cause: the grab holds the GIL for 30–90 ms. → `reflex_motor.MotorProcess` (same API, boosted child process).
Closed loop with it (`motor_test.py`): 10/10 clicks, drag ✓, tracking error p50 **1.5 px** (was 4.2), 0 late ticks,
max gap 11.6 ms, takeover detected after 6.8 ms.

## End to end over MCP (hub + tools, 2026-12-15)

`bench/mcp_e2e.py` (test window) and `bench/real_apps.py` (real apps), both through `reflex_mcp.py` exactly like a
harness, pure vision targets (no `reflex_tree` ids):

| Run | Result | Times |
|---|---|---|
| Test window: find text / icon | ocr conf 1.0 / vlm+det 0.75 | 0.2 s / 0.6–0.96 s |
| Test window: read, describe, check ×2 | all correct | 0.14 s, 0.5 s, 0.3 s |
| Test window: `act target=` ×4 | 3 clicked + hit; 1 refused (conf 0.4 < 0.6, point was right) | 0.45–0.8 s incl. motor move |
| Test window: drag Box → Ablage | in zone | 1.3 s |
| Calculator (dark mode): 7, Plus, 8, Gleich via `target` | display 15, `reflex_check` true, `reflex_read` contains 15 | 0.9–1.0 s per click |
| Paint: brush via "Pinsel-Werkzeug", `path` square, check, close, "Nicht speichern" | drawn (check true), closed unsaved | 1.2 s, 1.2 s, 0.3 s (OCR) |

Found on the way: Windows OCR misses light-on-dark text (dark-mode calculator read as "14s auf"); mostly-dark
images are now inverted before OCR (light scenes unchanged).

MCP protocol check with the official MCP Python SDK client (`bench/sdk_client.py`, SDK 2.1.1): initialize
(protocol 2025-06-18, server instructions), 12 tools listed, `reflex_control`/`reflex_state`/`reflex_read` text
results, `reflex_look` image + text block — all without errors. `bench/claude_mcp.py` (Claude Code headless as the
client) needs a logged-in `claude` CLI.
