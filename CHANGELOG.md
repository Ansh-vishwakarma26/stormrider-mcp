# Changelog

## Unreleased
- Voice mode: natural local voice with Qwen3-TTS (`stormrider setup --tts qwen`, NVIDIA GPU; own environment,
  streamed, first audio ~0.2 s, VRAM capped at 3 GB); `--tts`, `--voice`; Windows voice stays the fallback.
- Voice mode: `--mic` picks the microphone (name or index, `--mic list`).
- README: OpenRouter example `anthropic/claude-haiku-5.5` (the old Gemini id no longer exists there).

## 0.4.0

### New
- **`reflex_do`**: run a whole plan in one tool call (`click`, `type`, `hotkey`, `scroll`, `wait_ms`, `check`, `read`,
  or full `reflex_act` args). Same find → 120 Hz motor → settle path and safety gate as `reflex_act`; stops at the
  first failed step. Typing 23 × 47 = into the Windows Calculator and checking the display: one call, ~6.7 s.
- **Built-in agent (WIP)**: `stormrider agent "task" --model provider:model` with OpenRouter, OpenAI, Gemini,
  Anthropic, Ollama, LM Studio or any OpenAI-compatible server. Keys from environment variables only;
  README explains the OpenRouter setup.
- **Voice mode (WIP)**: `stormrider voice` — push-to-talk (F9), local speech recognition with faster-whisper
  (`large-v3-turbo` on an NVIDIA GPU, `small` on CPU), answers spoken with the Windows voice. Extras:
  `stormrider-mcp[voice]`, `stormrider-mcp[voice-gpu]`.
- The hub starts the **widget** automatically (`REFLEX_WIDGET=0` to opt out); the widget runs once per hub.

### Safer
- `type`/`hotkey` take `window=<title|hwnd>`: the hub focuses that window first and refuses (`wrong_window`,
  `window_not_found`) instead of typing into whatever is in front. `reflex_do` passes its plan window to keys.
- Built-in agent: keystrokes only into windows the task names or the agent opened itself; answers are grounded
  (numbers it reports must be on the screen).

### Faster / lighter
- The grounding model now requests an 8k context: Ollama defaulted to 128k on large GPUs, which took **17 GB** of
  VRAM for the 2B model; now **3.2 GB**.
- `reflex_check` matches number formatting to the screen (`1081` vs a German `1.081`).

## 0.3.1
- `stormrider setup`: one command for the local vision models (Ollama grounding model + OmniParser icon detector,
  exported to ONNX locally, never bundled).

## 0.3.0
- First public release: MCP server + local hub (UI tree, local OCR, 2B grounding model, icon detector, 120 Hz
  motor, safety layer), PyPI and the official MCP Registry.
