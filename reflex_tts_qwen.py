"""Stormrider voice output with Qwen3-TTS (local, NVIDIA GPU), streamed to the speakers.

Runs in its OWN Python environment (created by `stormrider setup --tts qwen`), never inside Stormrider's, because it
needs PyTorch + transformers. It imports nothing from Stormrider. Uses faster-qwen3-tts (CUDA graphs, MIT) on top of
Qwen3-TTS (Apache-2.0): first audio after ~0.2-0.3 s, ~4x faster than real time on an RTX 4090.

Protocol (one JSON object per line):
    stdin  -> {"text": "...", "speaker": "serena", "language": "de"}     (speaker/language optional)
    stdout <- {"ready": true, "load_s": 15.2, "vram_gb": 2.2}             once, after the model is loaded and warm
    stdout <- {"ok": true, "first_ms": 210, "seconds": 7.5}               after each sentence has been played
Logs go to stderr. Environment:
    STORMRIDER_TTS_VRAM_GB   hard VRAM cap for this process (default 3)
    STORMRIDER_TTS_MODEL     default Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice
"""
import json
import os
import sys
import time

LANGS = {"de": "German", "en": "English", "fr": "French", "es": "Spanish", "it": "Italian", "pt": "Portuguese",
         "ru": "Russian", "ja": "Japanese", "ko": "Korean", "zh": "Chinese"}
MODEL = os.environ.get("STORMRIDER_TTS_MODEL", "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice")


# The protocol owns the real stdout; everything else (library prints, progress bars, C-level output) goes to stderr.
_PROTO = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
os.dup2(2, 1)
sys.stdout = sys.stderr


def _out(obj) -> None:
    _PROTO.write(json.dumps(obj) + "\n")
    _PROTO.flush()


def _lang(code) -> str:
    c = str(code or "").strip()
    return LANGS.get(c.lower()[:2], c) if c else "Auto"


def main() -> int:
    import numpy as np
    import sounddevice as sd
    import torch

    cap = float(os.environ.get("STORMRIDER_TTS_VRAM_GB", "3"))
    if not torch.cuda.is_available():
        _out({"ready": False, "error": "no CUDA GPU available"})
        return 2
    total = torch.cuda.get_device_properties(0).total_memory
    torch.cuda.set_per_process_memory_fraction(min(1.0, cap * 1024**3 / total), 0)

    from faster_qwen3_tts import FasterQwen3TTS

    t0 = time.perf_counter()
    model = FasterQwen3TTS.from_pretrained(MODEL, max_seq_len=1024)
    default_speaker = os.environ.get("STORMRIDER_TTS_VOICE", "serena")
    for _ in model.generate_custom_voice_streaming(text="Bereit.", speaker=default_speaker, language="German",
                                                   chunk_size=8):
        pass  # warm-up: captures the CUDA graphs once
    _out({"ready": True, "load_s": round(time.perf_counter() - t0, 1),
          "vram_gb": round(torch.cuda.max_memory_allocated() / 1024**3, 2), "model": MODEL})

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        stream = None
        try:
            req = json.loads(line)
            text = str(req.get("text") or "").strip()
            if not text:
                _out({"ok": True, "first_ms": None, "seconds": 0})
                continue
            t = time.perf_counter()
            first = None
            stream = None
            for audio, sr, _timing in model.generate_custom_voice_streaming(
                    text=text, speaker=str(req.get("speaker") or default_speaker), language=_lang(req.get("language")),
                    chunk_size=8):
                if stream is None:
                    first = time.perf_counter() - t
                    stream = sd.OutputStream(samplerate=sr, channels=1, dtype="float32")
                    stream.start()
                stream.write(np.asarray(audio, dtype=np.float32).reshape(-1, 1))
            if stream is not None:
                time.sleep(0.15)  # let the device buffer drain
                stream.stop()
                stream.close()
            _out({"ok": True, "first_ms": round(first * 1000) if first is not None else None,
                  "seconds": round(time.perf_counter() - t, 2)})
        except Exception as e:  # keep serving; the caller falls back to another voice if needed
            import traceback
            traceback.print_exc()  # goes to the log (stderr)
            try:
                if stream is not None:
                    stream.abort()
                    stream.close()
            except Exception:
                pass
            _out({"ok": False, "error": f"{type(e).__name__}: {e}"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
