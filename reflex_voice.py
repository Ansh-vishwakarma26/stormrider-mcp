"""Talk to your PC: push-to-talk -> local speech-to-text -> Stormrider agent -> spoken answer.

    stormrider voice --model openrouter:anthropic/claude-sonnet-4.5
    stormrider voice --model ollama:qwen3-vl:4b-instruct --key f9 --lang de

Hold the push-to-talk key (default F9) while you speak, release to send. Speech recognition runs locally
(faster-whisper, GPU if available, else CPU); the answer is spoken with the Windows voice. Audio never
leaves the PC; only the transcribed text goes to the model you chose. Esc Esc stops the agent as usual,
Ctrl+C ends voice mode.

Needs: pip install "stormrider-mcp[voice]"  (faster-whisper + sounddevice)
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import sys
import time
from typing import Any, Dict, List, Optional

SAMPLE_RATE = 16000
KEYS = {**{f"f{i}": 0x6F + i for i in range(1, 13)}, "rctrl": 0xA3, "ralt": 0xA5, "capslock": 0x14,
        "scrolllock": 0x91, "pause": 0x13, "insert": 0x2D}


# ------------------------------------------------------------------ speech to text
def _add_cuda_dll_dirs() -> None:
    """Let CTranslate2 find cuBLAS/cuDNN from the pip wheels (stormrider-mcp[voice-gpu])."""
    if os.name != "nt":
        return
    import importlib.util
    for mod in ("nvidia.cublas", "nvidia.cudnn", "nvidia.cuda_runtime"):
        try:
            spec = importlib.util.find_spec(mod)
        except Exception:
            spec = None
        for root in (spec.submodule_search_locations if spec and spec.submodule_search_locations else []):
            bin_dir = os.path.join(root, "bin")
            if os.path.isdir(bin_dir):
                os.add_dll_directory(bin_dir)
                os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")


class Transcriber:
    GPU_DEFAULT, CPU_DEFAULT = "large-v3-turbo", "small"  # measured: turbo 0.09 s / ~1.7 GB VRAM, small 1.2 s on CPU

    def __init__(self, model: str = "auto", language: Optional[str] = None, device: str = "auto"):
        _add_cuda_dll_dirs()
        from faster_whisper import WhisperModel
        self.language = language
        self.model, self.device, self.name = None, None, None
        tries = [("cuda", "float16"), ("cpu", "int8")] if device == "auto" else [(device, "int8" if device == "cpu" else "float16")]
        last: Optional[Exception] = None
        for dev, ct in tries:
            name = model if model != "auto" else (self.GPU_DEFAULT if dev == "cuda" else self.CPU_DEFAULT)
            try:
                m = WhisperModel(name, device=dev, compute_type=ct)
                import numpy as np
                list(m.transcribe(np.zeros(SAMPLE_RATE // 2, np.float32), beam_size=1)[0])  # loads CUDA libs now
                self.model, self.device, self.name = m, dev, name
                break
            except Exception as e:  # missing CUDA/cuDNN DLLs -> fall back to CPU
                last = e
        if self.model is None:
            raise RuntimeError(f"could not load whisper model {model!r}: {last}")

    def __call__(self, audio) -> str:
        segs, _info = self.model.transcribe(audio, language=self.language, beam_size=1, vad_filter=True,
                                            condition_on_previous_text=False)
        return " ".join(s.text.strip() for s in segs).strip()


# ------------------------------------------------------------------ text to speech
class QwenSpeaker:
    """Natural local voice: Qwen3-TTS in its own environment (`stormrider setup --tts qwen`), streamed by a worker
    process (reflex_tts_qwen.py). Starts loading at once; the first say() waits until it is ready."""

    def __init__(self, python: str, language: Optional[str], voice: str = "serena"):
        import subprocess
        import tempfile
        self.language, self.voice, self.ready, self.info = language, voice, False, {}
        log = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "stormrider-mcp" / "tts-qwen.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, STORMRIDER_TTS_VOICE=voice)
        self.proc = subprocess.Popen([python, str(Path(__file__).resolve().parent / "reflex_tts_qwen.py")],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=open(log, "w"),
                                     text=True, encoding="utf-8", env=env,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def _read(self) -> dict:
        import json
        while True:
            line = self.proc.stdout.readline()
            if not line:
                return {"ok": False, "error": "voice process ended"}
            try:
                return json.loads(line)
            except ValueError:
                continue  # not a protocol line

    def wait_ready(self) -> bool:
        if not self.ready and self.proc.poll() is None:
            self.info = self._read()
            self.ready = bool(self.info.get("ready"))
        return self.ready

    def say(self, text: str) -> bool:
        import json
        if not text or not self.wait_ready():
            return False
        try:
            for attempt in (1, 2):  # one retry: a failed audio device or a hiccup should not cost the voice
                self.proc.stdin.write(json.dumps({"text": text, "speaker": self.voice, "language": self.language}) + "\n")
                self.proc.stdin.flush()
                res = self._read()
                if res.get("ok"):
                    return True
                print(f"[voice] qwen3-tts failed ({res.get('error', '?')}){' - retrying' if attempt == 1 else ''}",
                      flush=True)
                if self.proc.poll() is not None:
                    break
            return False
        except OSError as e:
            print(f"[voice] qwen3-tts failed ({e})", flush=True)
            return False

    def close(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


class Speaker:
    def __init__(self, language: Optional[str] = None, enabled: bool = True):
        self.voice = None
        if not enabled or os.name != "nt":
            return
        try:
            import win32com.client
            self.voice = win32com.client.Dispatch("SAPI.SpVoice")
            want = {"de": ("german", "deutsch"), "en": ("english",), "fr": ("french",), "es": ("spanish",)}.get(
                (language or "").lower(), ())
            if want:
                for v in self.voice.GetVoices():
                    if any(w in v.GetDescription().lower() for w in want):
                        self.voice.Voice = v
                        break
        except Exception:
            self.voice = None

    def say(self, text: str) -> None:
        if self.voice and text:
            try:
                self.voice.Speak(text)
            except Exception:
                pass


def make_speaker(kind: str, language: Optional[str], voice: str, enabled: bool = True):
    """--tts auto: Qwen3-TTS when `stormrider setup --tts qwen` was run, else the Windows voice."""
    if not enabled:
        return Speaker(language, enabled=False), "off"
    if kind in ("auto", "qwen"):
        try:
            import reflex_setup
            py = reflex_setup.tts_qwen_python()
        except Exception:
            py = None
        if py:
            return QwenSpeaker(str(py), language, voice), f"qwen3-tts ({voice})"
        if kind == "qwen":
            print("[voice] Qwen3-TTS is not set up; run: stormrider setup --tts qwen   (using the Windows voice)")
    return Speaker(language), "windows"


# ------------------------------------------------------------------ push-to-talk recording
def key_down(vk: int) -> bool:
    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)


def list_mics() -> List[str]:
    import sounddevice as sd
    out = []
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0:
            out.append(f"{i:3d}  {d['name']}  ({sd.query_hostapis(d['hostapi'])['name']})")
    return out


def resolve_mic(mic: Optional[str]) -> Optional[int]:
    """--mic: device index or part of its name (e.g. "USB Audio CODEC"); None = Windows default input."""
    if not mic:
        return None
    import sounddevice as sd
    if str(mic).isdigit():
        return int(mic)
    needle = str(mic).lower()
    hits = [(d["hostapi"], i) for i, d in enumerate(sd.query_devices())
            if d["max_input_channels"] > 0 and needle in d["name"].lower()]
    if not hits:
        raise ValueError(f"no microphone matches {mic!r}; see `stormrider voice --mic list`")
    return min(hits)[1]  # lowest host API first (MME on Windows: most compatible)


def record_while_held(vk: int, max_s: float = 60.0, device: Optional[int] = None):
    import numpy as np
    import sounddevice as sd
    rate = int(sd.query_devices(device, "input")["default_samplerate"])  # record at the device rate ...
    chunks: List[Any] = []
    with sd.InputStream(samplerate=rate, channels=1, dtype="float32", device=device,
                        callback=lambda data, frames, t, status: chunks.append(data.copy())):
        t0 = time.time()
        while key_down(vk) and time.time() - t0 < max_s:
            time.sleep(0.02)
    audio = np.concatenate(chunks)[:, 0] if chunks else np.zeros(0, np.float32)
    if rate != SAMPLE_RATE and len(audio):  # ... and resample to 16 kHz for Whisper
        n = int(len(audio) * SAMPLE_RATE / rate)
        audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio).astype(np.float32)
    return audio


def run(argv: Optional[List[str]] = None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="stormrider voice", description="talk to your PC (push-to-talk)")
    p.add_argument("--model", "-m", default=None, help="provider:model for the agent (see `stormrider agent -h`)")
    p.add_argument("--key", default="f9", help=f"push-to-talk key: {', '.join(KEYS)} (default f9)")
    p.add_argument("--lang", default=None, help="speech language, e.g. de or en (default: auto-detect)")
    p.add_argument("--whisper", default="auto", help="whisper model: auto (large-v3-turbo on an NVIDIA GPU, small on CPU), "
                                                      "tiny, base, small, medium, large-v3-turbo")
    p.add_argument("--no-speak", action="store_true", help="print answers only, do not read them aloud")
    p.add_argument("--tts", default="auto", choices=["auto", "qwen", "windows"],
                   help="voice output: qwen = natural local voice (stormrider setup --tts qwen, NVIDIA GPU), "
                        "windows = built-in Windows voice, auto = qwen if set up (default)")
    p.add_argument("--voice", default="serena", help="Qwen3-TTS speaker (default serena)")
    p.add_argument("--mic", default=None, help="microphone: index or part of its name, e.g. \"USB Audio CODEC\" "
                                               "(default: Windows default input); --mic list shows all")
    a = p.parse_args(argv)

    if os.name != "nt":
        print("voice mode is Windows-only for now")
        return 2
    vk = KEYS.get(a.key.lower())
    if vk is None:
        print(f"unknown key {a.key!r}; choose one of {', '.join(KEYS)}")
        return 2
    try:
        import sounddevice  # noqa: F401
        import faster_whisper  # noqa: F401
    except ImportError:
        print('voice mode needs extra packages:  pip install "stormrider-mcp[voice]"\n'
              '  (with uvx:  uvx --from "stormrider-mcp[voice]" stormrider voice)')
        return 2

    if a.mic == "list":
        print("\n".join(list_mics()))
        return 0
    try:
        mic = resolve_mic(a.mic)
    except ValueError as e:
        print(f"error: {e}")
        return 2
    import sounddevice as sd
    mic_name = sd.query_devices(mic, "input")["name"]

    import reflex_agent
    import reflex_client
    from reflex_llm import LLMError
    try:  # voice, hub and pill are one unit: if voice starts the hub, quitting voice stops it again
        started_hub = not reflex_client.hub_alive()
    except Exception:
        started_hub = False
    try:
        agent = reflex_agent.Agent(a.model, on_event=reflex_agent.print_events)
    except LLMError as e:
        print(f"error: {e}")
        return 2
    print("[voice] work in progress - feedback welcome: github.com/makersradar/stormrider-mcp/issues/4", flush=True)
    print(f"[voice] loading speech recognition ({a.whisper}) ...", flush=True)
    stt = Transcriber(a.whisper, a.lang)
    speaker, tts_name = make_speaker(a.tts, a.lang, a.voice, enabled=not a.no_speak)
    fallback = Speaker(a.lang, enabled=not a.no_speak) if isinstance(speaker, QwenSpeaker) else None
    print(f"[voice] ready: hold {a.key.upper()} and speak, release to send. Model {agent.llm.name}, "
          f"speech: {stt.name} on {stt.device}, mic: {mic_name}, voice: {tts_name}. Esc Esc stops an action, Ctrl+C quits.", flush=True)
    try:
        while True:
            while not key_down(vk):
                time.sleep(0.03)
            print("[voice] listening ...", flush=True)
            audio = record_while_held(vk, device=mic)
            if len(audio) < SAMPLE_RATE * 0.3:
                continue
            t0 = time.time()
            text = stt(audio)
            if not text:
                print("[voice] (nothing understood)", flush=True)
                continue
            print(f"[you] {text}   ({time.time() - t0:.1f} s)", flush=True)
            res = agent.run(text)
            print(f"[stormrider] {res['text']}   ({res['steps']} steps, {res.get('seconds')} s)", flush=True)
            if speaker.say(res["text"]) is False and fallback is not None:
                fallback.say(res["text"])  # Qwen voice failed -> Windows voice
    except KeyboardInterrupt:
        print("\n[voice] bye")
    finally:
        if isinstance(speaker, QwenSpeaker):
            speaker.close()
        if started_hub:
            try:
                reflex_client.shutdown()
                print("[voice] hub and widget stopped")
            except Exception:
                pass
        return 0


if __name__ == "__main__":
    sys.exit(run())
