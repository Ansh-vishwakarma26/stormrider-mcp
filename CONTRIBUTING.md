# Contributing to Stormrider

Thanks for jumping in! Stormrider is young and moves fast — issues, benchmarks on your apps and PRs are all welcome.

## Setup (Windows 10/11, Python ≥ 3.10)

```powershell
git clone https://github.com/makersradar/stormrider-mcp; cd stormrider-mcp
python -m venv .venv; .venv\Scripts\pip install -e .[vision]
ollama pull maternion/mai-ui:2b
python reflex_cli.py doctor        # capture + environment check
python bench\mcp_e2e.py            # end-to-end over MCP on a built-in test window (safe: own window only)
python bench\sdk_client.py         # protocol check with the official MCP SDK client
```

## Ground rules

- **Safety is not optional.** Every input path goes through the hub's action gate (takeover, kill switch,
  confirmations). Benchmarks and tests only act in windows they opened themselves and check that the window is in
  front before sending input. Never kill or close windows a script did not open.
- **Privacy.** No screenshots, window titles, file names or account names of your own machine in commits —
  redact benchmark results of private scenes (see `bench/run_pipeline.py`).
- **Measure.** Speed and accuracy claims come with a script in `bench/` and numbers in `bench/RESULTS.md`.
- Keep the hub dependency-light: optional features degrade gracefully when a package or model is missing.

## Good first issues (ideas)

- macOS port: capture (ScreenCaptureKit), accessibility tree (AXUIElement), input (CGEvent), OCR (Vision framework)
- Linux port: capture (PipeWire/X11), AT-SPI tree, input (uinput/xdotool), OCR (Tesseract/PaddleOCR)
- `reflex_do`: execute a multi-step plan in the hub with one model round-trip
- Benchmark more apps (Office, browsers, Electron apps, games) and themes; add them to `bench/capture_gt.py`
- Try other local grounding models via `REFLEX_VLM_MODEL` and report accuracy/latency
- Overlay that shows the target before the click
- Push-to-talk voice input → local STT (standalone mode)

## Pull requests

Small, focused PRs with a short description of what you measured. Please run `bench/mcp_e2e.py` before opening one
if you touched the hub, vision or motor.
