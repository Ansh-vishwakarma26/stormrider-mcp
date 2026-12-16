"""stormrider setup: fetch the local models Stormrider's vision layer uses.

    stormrider setup              # both steps, asks before downloading
    stormrider setup --yes        # no questions (CI, scripts)
    stormrider setup --skip-ollama | --skip-detector | --force
    stormrider setup --tts qwen   # optional: natural local voice for `stormrider voice` (NVIDIA GPU, ~5 GB disk)

1. GUI-grounding model (MAI-UI 2B) via Ollama: `ollama pull maternion/mai-ui:2b`.
   Ollama itself is not installed for you: https://ollama.com/download (or `winget install Ollama.Ollama`).
2. Icon detector: downloads Microsoft's OmniParser v2 `icon_detect` weights (AGPL-3.0) from Hugging Face and exports
   them to ONNX in a throw-away environment (Ultralytics + CPU PyTorch, removed afterwards), into
   %LOCALAPPDATA%\\stormrider-mcp\\models\\omniparser\\icon_detect\\model.onnx. The weights are never bundled with
   Stormrider; you download them from the original source under their license.
3. Optional (--tts qwen): Qwen3-TTS (Apache-2.0) with faster-qwen3-tts (MIT) in its own environment
   %LOCALAPPDATA%\\stormrider-mcp\\tts-qwen (PyTorch with CUDA), used by `stormrider voice --tts qwen`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import List, Optional

VLM_MODEL = os.environ.get("REFLEX_VLM_MODEL", "maternion/mai-ui:2b")
HF_BASE = "https://huggingface.co/microsoft/OmniParser-v2.0/resolve/main/icon_detect/"
WEIGHTS = ("model.pt", "model.yaml", "train_args.yaml")
EXPORT_DEPS = ["ultralytics>=8.3,<9", "torch", "onnx", "onnxslim"]
LICENSE_NOTE = (
    "The icon detector is Microsoft's OmniParser v2 `icon_detect` model, licensed AGPL-3.0\n"
    "(https://huggingface.co/microsoft/OmniParser-v2.0). It is downloaded from Hugging Face to this PC and\n"
    "converted to ONNX locally. Stormrider (MIT) does not bundle or redistribute it."
)

EXPORT_SCRIPT = r"""
import sys
from ultralytics import YOLO
p = YOLO(sys.argv[1]).export(format="onnx", imgsz=1280, opset=17, dynamic=False, simplify=False, nms=False)
print("EXPORTED", p)
"""


def detector_dest() -> Path:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / "stormrider-mcp" / "models" / "omniparser" / "icon_detect" / "model.onnx"


def _say(msg: str) -> None:
    print(f"[setup] {msg}", flush=True)


def _ask(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin or not sys.stdin.isatty():
        _say(f"{question} -> skipped (not interactive; pass --yes)")
        return False
    return input(f"{question} [Y/n] ").strip().lower() in ("", "y", "yes", "j", "ja")


def _download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "stormrider-setup"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done, last = 0, 0.0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total and time.time() - last > 1.0:
                last = time.time()
                print(f"\r[setup]   {dest.name}: {done * 100 // total} % of {total / 1e6:.0f} MB", end="", flush=True)
    if total:
        print(f"\r[setup]   {dest.name}: done ({total / 1e6:.0f} MB)          ", flush=True)


# ------------------------------------------------------------------ step 1: Ollama model
def setup_ollama(yes: bool) -> bool:
    exe = shutil.which("ollama")
    if not exe:
        _say("Ollama not found. Install it from https://ollama.com/download (or: winget install Ollama.Ollama),")
        _say(f"then run: ollama pull {VLM_MODEL}   (or rerun: stormrider setup)")
        return False
    try:
        have = subprocess.run([exe, "list"], capture_output=True, text=True, timeout=30).stdout
    except Exception:
        have = ""
    if VLM_MODEL.split(":")[0] in have and (":" not in VLM_MODEL or VLM_MODEL.split(":")[1] in have):
        _say(f"grounding model {VLM_MODEL}: already installed")
        return True
    if not _ask(f"Download the grounding model {VLM_MODEL} with Ollama (~1.5 GB)?", yes):
        return False
    _say(f"ollama pull {VLM_MODEL}")
    return subprocess.run([exe, "pull", VLM_MODEL]).returncode == 0


# ------------------------------------------------------------------ step 2: icon detector
def _venv_python(venv: Path) -> Path:
    return venv / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")


def _make_export_env(work: Path) -> Path:
    """A throw-away venv with Ultralytics + CPU PyTorch. Uses uv when available (much faster)."""
    venv = work / "venv"
    uv = shutil.which("uv")
    if uv:
        subprocess.run([uv, "venv", "-q", "--python", "3.12", str(venv)], check=True)
        subprocess.run([uv, "pip", "install", "-q", "--python", str(_venv_python(venv)), *EXPORT_DEPS], check=True)
    else:
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
        subprocess.run([str(_venv_python(venv)), "-m", "pip", "install", "-q", *EXPORT_DEPS], check=True)
    return _venv_python(venv)


def verify_onnx(path: Path) -> str:
    import numpy as np
    import onnxruntime as ort
    s = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    i = s.get_inputs()[0]
    if list(i.shape) != [1, 3, 1280, 1280]:
        raise RuntimeError(f"unexpected input shape {i.shape}")
    out = s.run(None, {i.name: np.zeros((1, 3, 1280, 1280), np.float32)})[0]
    if out.shape[:2] != (1, 5):
        raise RuntimeError(f"unexpected output shape {out.shape}")
    return f"input {i.shape}, output {list(out.shape)}"


def setup_detector(yes: bool, force: bool = False, dest: Optional[Path] = None) -> bool:
    dest = Path(dest or detector_dest())
    if dest.is_file() and not force:
        _say(f"icon detector: already installed at {dest}")
        return True
    print(LICENSE_NOTE, flush=True)
    if not _ask("Download the weights (~40 MB) and convert them (needs ~1 GB of temporary build tools)?", yes):
        return False
    work = Path(tempfile.mkdtemp(prefix="stormrider-setup-"))
    try:
        wdir = work / "icon_detect"
        wdir.mkdir()
        for name in WEIGHTS:
            _say(f"downloading {HF_BASE}{name}")
            _download(HF_BASE + name, wdir / name)
        _say("creating a temporary export environment (Ultralytics + CPU PyTorch) ...")
        py = _make_export_env(work)
        _say("exporting to ONNX (1280 px, opset 17) ...")
        r = subprocess.run([str(py), "-c", EXPORT_SCRIPT, str(wdir / "model.pt")], capture_output=True, text=True,
                           env={**os.environ, "YOLO_OFFLINE": "1", "ULTRALYTICS_SETTINGS": "0"})
        onnx = wdir / "model.onnx"
        if r.returncode != 0 or not onnx.is_file():
            _say("export failed:\n" + (r.stdout[-2000:] + r.stderr[-2000:]))
            return False
        _say("checking the model: " + verify_onnx(onnx))
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(onnx, dest)
        shutil.copyfile(wdir / "model.yaml", dest.parent / "model.yaml")
        _say(f"icon detector installed: {dest}")
        return True
    finally:
        shutil.rmtree(work, ignore_errors=True)


TTS_QWEN_DEPS = ["faster-qwen3-tts==0.5.4", "transformers==5.15.1", "sounddevice", "soundfile"]
TORCH_CUDA_INDEX = "https://download.pytorch.org/whl/cu128"


def tts_qwen_env() -> Path:
    if os.environ.get("STORMRIDER_TTS_QWEN_ENV"):
        return Path(os.environ["STORMRIDER_TTS_QWEN_ENV"])
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / "stormrider-mcp" / "tts-qwen"


def tts_qwen_python() -> Optional[Path]:
    py = _venv_python(tts_qwen_env())
    return py if py.exists() else None


def setup_tts_qwen(yes: bool, force: bool = False) -> bool:
    """Own venv with CUDA PyTorch + faster-qwen3-tts, then a test sentence (downloads the model, ~2 GB)."""
    if not shutil.which("nvidia-smi"):
        _say("Qwen3-TTS needs an NVIDIA GPU (nvidia-smi not found); skipped. `stormrider voice` uses the Windows voice.")
        return False
    venv = tts_qwen_env()
    if tts_qwen_python() and not force:
        _say(f"Qwen3-TTS environment already there: {venv}")
    else:
        if not _ask(f"Install Qwen3-TTS (PyTorch with CUDA, ~5 GB) into {venv}?", yes):
            return False
        uv = shutil.which("uv")
        if uv:
            subprocess.run([uv, "venv", "-q", "--python", "3.12", str(venv)], check=True)
            pip = [uv, "pip", "install", "-q", "--python", str(_venv_python(venv))]
        else:
            subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
            pip = [str(_venv_python(venv)), "-m", "pip", "install", "-q"]
        _say("installing PyTorch (CUDA) ...")
        subprocess.run([*pip, "torch", "--index-url", TORCH_CUDA_INDEX], check=True)
        _say("installing faster-qwen3-tts ...")
        subprocess.run([*pip, *TTS_QWEN_DEPS], check=True)
    _say("loading the voice model and saying a test sentence (first time downloads ~2 GB) ...")
    worker = Path(__file__).resolve().parent / "reflex_tts_qwen.py"
    p = subprocess.Popen([str(_venv_python(venv)), str(worker)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
    import json
    try:
        ready = json.loads(p.stdout.readline() or "{}")
        if not ready.get("ready"):
            _say(f"Qwen3-TTS did not start: {ready.get('error') or 'unknown error'}")
            return False
        p.stdin.write(json.dumps({"text": "Hallo, ich bin Stormrider. Die Sprachausgabe ist bereit.",
                                  "language": "de"}) + "\n")
        p.stdin.flush()
        done = json.loads(p.stdout.readline() or "{}")
        _say(f"Qwen3-TTS ready: loaded in {ready.get('load_s')} s, {ready.get('vram_gb')} GB VRAM, "
             f"first audio after {done.get('first_ms')} ms. Use: stormrider voice --tts qwen")
        return bool(done.get("ok"))
    finally:
        try:
            p.stdin.close()
            p.wait(timeout=20)
        except Exception:
            p.kill()


def _restart_hub() -> None:
    try:
        import reflex_client
        if reflex_client.hub_alive():
            reflex_client.shutdown()
            _say("stopped the running hub; it restarts with the new models on the next tool call")
    except Exception:
        pass


def run(argv: Optional[List[str]] = None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="stormrider setup", description="download the local vision models")
    p.add_argument("--yes", "-y", action="store_true", help="do not ask")
    p.add_argument("--skip-ollama", action="store_true")
    p.add_argument("--skip-detector", action="store_true")
    p.add_argument("--force", action="store_true", help="re-create the icon detector even if present")
    p.add_argument("--dest", default=None, help=argparse.SUPPRESS)
    p.add_argument("--tts", choices=["qwen"], default=None,
                   help="only set up a local voice for `stormrider voice`: qwen = Qwen3-TTS (NVIDIA GPU)")
    a = p.parse_args(argv)
    if a.tts == "qwen":
        return 0 if setup_tts_qwen(a.yes, a.force) else 1
    ok = True
    if not a.skip_ollama:
        ok &= setup_ollama(a.yes)
    if not a.skip_detector:
        ok &= setup_detector(a.yes, a.force, Path(a.dest) if a.dest else None)
    _restart_hub()
    _say("done." if ok else "finished with steps skipped or failed (see above).")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(run())
