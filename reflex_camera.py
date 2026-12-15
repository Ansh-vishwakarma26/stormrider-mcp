"""stormrider-mcp camera — one-shot webcam / capture-device snapshots via ffmpeg.

The camera is the second input channel next to the screen: point it at a
handwritten list, a whiteboard, a product, a bill — the frame goes straight
into a vision model, same as a screen keyframe.

Windows uses DirectShow (dshow) device names. Frames are read from ffmpeg's
stdout pipe, so nothing touches the disk unless ``save_path`` is passed.

    list_devices()                       -> ["Cam Link 4K", ...]
    snapshot(device=None, save_path=None) -> metadata + image_bytes
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional

def safe_jpeg_path(path: str) -> str:
    """save_path hardening: only *.jpg/*.jpeg, never overwrite a file that is not a JPEG (an agent misled by
    on-screen prompt injection must not be able to clobber arbitrary files)."""
    p = os.path.abspath(os.path.expanduser(str(path)))
    if os.path.splitext(p)[1].lower() not in (".jpg", ".jpeg"):
        raise ValueError(f"save_path must end in .jpg or .jpeg: {path!r}")
    if os.path.exists(p):
        if os.path.isdir(p):
            raise ValueError(f"save_path is a directory: {path!r}")
        with open(p, "rb") as fh:
            if fh.read(3) != b"\xff\xd8\xff":
                raise ValueError(f"refusing to overwrite a non-JPEG file: {path!r}")
    return p


def _import_pil_image():
    """Import Pillow's Image; fall back to the user site if the bundled venv's pyds refuse to load."""
    try:
        from PIL import Image as _Image
        return _Image
    except Exception:
        import sys as _sys

        _appdata = os.environ.get("APPDATA")
        _fallback = os.path.join(
            _appdata, "Python", f"Python{_sys.version_info.major}{_sys.version_info.minor}", "site-packages"
        ) if _appdata else None
        if _fallback and os.path.isdir(os.path.join(_fallback, "PIL")):
            for _k in [k for k in list(_sys.modules) if k == "PIL" or k.startswith("PIL.")]:
                _sys.modules.pop(_k, None)
            if _fallback in _sys.path:
                _sys.path.remove(_fallback)
            _sys.path.insert(0, _fallback)
            try:
                from PIL import Image as _Image
                return _Image
            except Exception:
                return None
        return None


Image = _import_pil_image()

_DEVICE_RE = re.compile(r'"([^"]+)"\s*\((video)\)')
FFMPEG = os.environ.get("REFLEX_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(args: List[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        [FFMPEG, "-hide_banner", *args],
        capture_output=True,
        timeout=timeout,
        creationflags=_NO_WINDOW,
    )


def list_devices(timeout: float = 15.0) -> List[str]:
    """Names of local video capture devices (dshow on Windows)."""
    try:
        proc = _run(["-loglevel", "info", "-list_devices", "true", "-f", "dshow", "-i", "dummy"], timeout)
    except Exception:
        return []
    text = (proc.stderr or b"").decode("utf-8", errors="replace")
    names: List[str] = []
    for m in _DEVICE_RE.finditer(text):
        if m.group(1) not in names:
            names.append(m.group(1))
    return names


def snapshot(
    device: Optional[str] = None,
    save_path: Optional[str] = None,
    quality: int = 3,
    timeout: float = 20.0,
) -> Dict[str, Any]:
    """Grab one JPEG frame from the camera. Returns metadata + ``image_bytes``."""
    t0 = time.perf_counter()
    devices = list_devices()
    dev = device or os.environ.get("REFLEX_CAMERA") or (devices[0] if devices else None)
    meta: Dict[str, Any] = {
        "ok": False,
        "device": dev,
        "devices": devices,
        "mime": "image/jpeg",
        "width": 0,
        "height": 0,
        "bytes": 0,
        "ms": 0.0,
        "saved_to": None,
        "error": None,
        "image_bytes": None,
    }
    if not dev:
        meta["error"] = "no camera device found (ffmpeg dshow)"
        meta["ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        return meta
    try:
        proc = _run(
            [
                "-loglevel", "error",
                "-f", "dshow",
                "-i", f'video={dev}',
                "-frames:v", "1",
                "-q:v", str(int(quality)),
                "-f", "image2",
                "-vcodec", "mjpeg",
                "pipe:1",
            ],
            timeout,
        )
    except Exception as exc:
        meta["error"] = f"ffmpeg failed: {exc!r}"
        meta["ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        return meta

    data = proc.stdout or b""
    if proc.returncode != 0 or not data.startswith(b"\xff\xd8"):
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        meta["error"] = f"no frame from {dev!r}: {err[:300] or 'empty output'}"
        meta["ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        return meta

    if Image is not None:
        try:
            with Image.open(io.BytesIO(data)) as im:
                meta["width"], meta["height"] = im.size
        except Exception:
            pass
    meta["bytes"] = len(data)
    meta["ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    meta["ok"] = True
    meta["image_bytes"] = data
    if save_path:
        save_path = safe_jpeg_path(save_path)
        os.makedirs(os.path.dirname(os.path.abspath(save_path)), exist_ok=True)
        with open(save_path, "wb") as fh:
            fh.write(data)
        meta["saved_to"] = os.path.abspath(save_path)
    return meta


def public(meta: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in meta.items() if k != "image_bytes"}


# --------------------------------------------------------------------------
# Intent: "react when the user brings the camera up"
# --------------------------------------------------------------------------

_CAM_WORDS = re.compile(
    r"(?i)(webcam|\bcamera\b|\bcam\b|kamera|selfie|foto\w*|\bphoto\w*|scan(nen|st)?\b|"
    r"in die kamera|vor die kamera|ich\s+zeig\s+(dir|euch)\s+(mal\s+)?(was|das|hier)|"
    r"lass\s+mich\s+dir\s+(mal\s+)?(was|das)\s+zeigen|look\s+at\s+(this|that)|check\s+this\s+out|"
    r"schau\s+dir\s+das\s+an|sieh\s+dir\s+das\s+an|guck\s+dir\s+das\s+an)"
)

_DEICTIC_INTENT = re.compile(
    r"(?i)(schau\w*|guck\w*|kuck\w*|sieh\w*)\s+(mal\s+)?(hier|drauf|darauf|das\s+an)"
)

_DOC_WORDS = re.compile(
    r"(?i)(zettel|notiz\w*|liste|brief|rechnung|quittung|papier|handschrift\w*|handwritten|whiteboard|tafel)"
)

_READ_WORDS = re.compile(
    r"(?i)(lies|lesen|abtippen|abschreiben|tipp\w*\s+ab|digit\w*|erfass\w*|übernimm|was\s+steht|"
    r"schau\w*|guck\w*|sieh\w*|zeig\w*|hier\b|foto\w*)"
)


def camera_intent(text: str) -> Optional[str]:
    """Best-effort trigger: does this user message ask the agent to LOOK at something?

    Returns the matched fragment or None. Deliberately heuristic — a false
    positive costs one webcam frame (~0.6 s); a false negative costs a lost
    "hold on, look at this" moment.
    """
    if not text or not isinstance(text, str):
        return None
    m = _CAM_WORDS.search(text)
    if m:
        return m.group(0)
    m = _DEICTIC_INTENT.search(text)
    if m:
        return m.group(0)
    doc = _DOC_WORDS.search(text)
    if doc and _READ_WORDS.search(text):
        return doc.group(0)
    return None


# --------------------------------------------------------------------------
# Steady capture: wait until the picture stops moving (hand-held paper)
# --------------------------------------------------------------------------

def _frame_diff_ratio(prev_bytes: bytes, cur_bytes: bytes) -> Optional[float]:
    """Fraction of changed pixels between two JPEG frames (downscaled). None if unavailable."""
    if Image is None:
        return None
    try:
        import io as _io

        a = Image.open(_io.BytesIO(prev_bytes)).convert("L").resize((160, 90))
        b = Image.open(_io.BytesIO(cur_bytes)).convert("L").resize((160, 90))
        pa, pb = a.tobytes(), b.tobytes()
        changed = sum(1 for x, y in zip(pa, pb) if abs(x - y) > 16)
        return changed / float(len(pa))
    except Exception:
        return None


def capture_steady(
    device: Optional[str] = None,
    save_path: Optional[str] = None,
    timeout_ms: int = 6000,
    interval_ms: int = 350,
    change_ratio: float = 0.01,
) -> Dict[str, Any]:
    """Grab frames until two consecutive frames agree (steady picture) or timeout.

    Ideal for "hold the list up to the camera": returns the last (sharp, still)
    frame plus ``steady`` and ``attempts``.
    """
    t0 = time.perf_counter()
    deadline = t0 + max(300, int(timeout_ms)) / 1000.0
    prev_meta = snapshot(device=device, save_path=None)
    attempts = 1
    last = prev_meta
    steady = False
    while True:
        if not prev_meta.get("ok"):
            break
        if time.perf_counter() >= deadline:
            break
        time.sleep(max(50, int(interval_ms)) / 1000.0)
        cur = snapshot(device=device, save_path=None)
        attempts += 1
        last = cur
        if not cur.get("ok"):
            break
        ratio = _frame_diff_ratio(prev_meta["image_bytes"], cur["image_bytes"])
        if ratio is not None and ratio <= change_ratio:
            steady = True
            break
        prev_meta = cur
    out = dict(last)
    out["steady"] = steady
    out["attempts"] = attempts
    out["total_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    if save_path and out.get("image_bytes"):
        save_path = safe_jpeg_path(save_path)
        os.makedirs(os.path.dirname(os.path.abspath(save_path)), exist_ok=True)
        with open(save_path, "wb") as fh:
            fh.write(out["image_bytes"])
        out["saved_to"] = os.path.abspath(save_path)
    return out
