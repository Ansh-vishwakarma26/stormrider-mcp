"""stormrider-mcp core - a change-gated screen watcher.

The watcher captures the desktop at a fixed rate, measures what actually
changed between frames (tile diff on a downscaled grayscale copy), keeps a
small in-memory ring of keyframes, and exposes three questions any
computer-use agent needs:

    state()         where am I right now? (changing / settling / ready)
    wait_settled()  block until the UI stopped changing
    wait_change()   block until the UI changed again

Frames never touch the disk unless the caller asks for a save_path.
No network, no model, no API key.
"""

from __future__ import annotations

import io
import os
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional


def _import_pil():
    """Import Pillow; fall back to the user site if the bundled venv's pyds refuse to load."""
    try:
        from PIL import Image as _Image, ImageChops as _Chops, ImageGrab as _Grab
        return _Image, _Chops, _Grab, None
    except Exception as first:
        import sys as _sys

        _appdata = os.environ.get("APPDATA")
        if _appdata:
            _user_site = os.path.join(
                _appdata,
                "Python",
                f"Python{_sys.version_info.major}{_sys.version_info.minor}",
                "site-packages",
            )
            if os.path.isdir(_user_site) and _user_site not in _sys.path:
                _sys.path.append(_user_site)
                try:
                    from PIL import Image as _Image, ImageChops as _Chops, ImageGrab as _Grab
                    return _Image, _Chops, _Grab, None
                except Exception as second:
                    return None, None, None, f"{first!r}; user-site fallback: {second!r}"
        return None, None, None, repr(first)


Image, ImageChops, ImageGrab, _PIL_ERR = _import_pil()

try:
    import reflex_gdi as _gdi
except Exception:
    _gdi = None


def _diff_ratio(a, b, threshold: int = 10) -> float:
    """Fraction of pixels whose grayscale value moved by > threshold."""
    if a is None or b is None or a.size != b.size:
        return 1.0
    diff = ImageChops.difference(a, b)
    hist = diff.histogram()
    changed = sum(hist[threshold:])
    total = a.size[0] * a.size[1]
    return changed / total if total else 0.0


class ScreenWatcher:
    def __init__(
        self,
        fps: float = 4.0,
        downscale: int = 4,
        change_threshold: float = 0.008,
        settle_ms: int = 350,
        keyframe_max: int = 20,
        jpeg_quality: int = 75,
        max_dim: int = 1280,
    ) -> None:
        self.fps = max(0.5, float(fps))
        self.downscale = max(1, int(downscale))
        self.change_threshold = float(change_threshold)
        self.settle_ms = max(50, int(settle_ms))
        self.keyframe_max = max(2, int(keyframe_max))
        self.jpeg_quality = int(jpeg_quality)
        self.max_dim = int(max_dim)

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._running = False
        self._thread: Optional[threading.Thread] = None

        self._screen_w = 0
        self._screen_h = 0
        self._prev_small = None
        self._prev_kf_small = None
        self._ui_state = "ready"  # changing | settling | ready
        self._last_change_ts = 0.0
        self._last_capture_ts = 0.0
        self._frame_count = 0
        self._change_count = 0
        self._last_diff = 0.0
        self._last_error: Optional[str] = None
        self._kf_request = 0
        self._kf_request_done = 0
        self._gdi_cap = None
        self._engine = "pil"
        self._excludes = []  # screen rects [x,y,w,h] masked out of the diff
        self._overlay_excludes: List[List[int]] = []

        self._keyframes: Deque[Dict[str, Any]] = deque(maxlen=self.keyframe_max)

    @property
    def running(self) -> bool:
        return self._running

    def _init_gdi(self) -> None:
        if _gdi is None or not _gdi.available():
            self._engine = "pil"
            return
        try:
            self._gdi_cap = _gdi.GdiCapture()
            self._engine = "gdi"
        except Exception as exc:
            self._gdi_cap = None
            self._engine = "pil"
            self._last_error = f"gdi init failed ({exc}), using pil"

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._thread = threading.Thread(target=self._loop, name="reflex-watcher", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._gdi_cap is not None:
            try:
                self._gdi_cap.close()
            except Exception:
                pass
            self._gdi_cap = None

    def state(self) -> Dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            kf_age = (now - self._keyframes[-1]["ts"]) * 1000.0 if self._keyframes else None
            return {
                "running": self._running,
                "engine": self._engine,
                "ui_state": self._ui_state,
                "screen": {"w": self._screen_w, "h": self._screen_h},
                "frames": self._frame_count,
                "changes": self._change_count,
                "keyframes": len(self._keyframes),
                "last_diff": round(self._last_diff, 5),
                "since_change_ms": int((now - self._last_change_ts) * 1000) if self._last_change_ts else None,
                "keyframe_age_ms": int(kf_age) if kf_age is not None else None,
                "error": self._last_error,
            }

    def latest_keyframe(self) -> Optional[bytes]:
        with self._lock:
            return self._keyframes[-1]["jpeg"] if self._keyframes else None

    def keyframes(self, limit: int = 5) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._keyframes)[-limit:]
            return [
                {"ts": k["ts"], "w": k["w"], "h": k["h"], "bytes": len(k["jpeg"]), "diff": k["diff"]}
                for k in items
            ]

    def wait_settled(self, timeout_ms: int = 8000, quiet_ms: Optional[int] = None) -> Dict[str, Any]:
        quiet = (quiet_ms if quiet_ms is not None else self.settle_ms) / 1000.0
        deadline = time.monotonic() + max(0.05, timeout_ms / 1000.0)
        with self._lock:
            while self._running:
                now = time.monotonic()
                settled = (
                    self._ui_state == "ready"
                    and (self._last_change_ts == 0.0 or (now - self._last_change_ts) >= quiet)
                )
                if settled:
                    return {"settled": True, "waited_ms": 0, **self._locked_summary(now)}
                rem = deadline - now
                if rem <= 0:
                    return {"settled": False, "timed_out": True, **self._locked_summary(now)}
                self._cond.wait(timeout=min(rem, 0.25))
            return {"settled": False, "running": False}

    def wait_change(self, timeout_ms: int = 8000) -> Dict[str, Any]:
        deadline = time.monotonic() + max(0.05, timeout_ms / 1000.0)
        with self._lock:
            baseline = self._change_count
            while self._running:
                if self._change_count > baseline:
                    return {"changed": True, **self._locked_summary(time.monotonic())}
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return {"changed": False, "timed_out": True, **self._locked_summary(time.monotonic())}
                self._cond.wait(timeout=min(rem, 0.25))
            return {"changed": False, "running": False}

    def _locked_summary(self, now: float) -> Dict[str, Any]:
        return {
            "ui_state": self._ui_state,
            "changes": self._change_count,
            "last_diff": round(self._last_diff, 5),
            "since_change_ms": int((now - self._last_change_ts) * 1000) if self._last_change_ts else None,
        }

    def _loop(self) -> None:
        period = 1.0 / self.fps
        if self._gdi_cap is None:
            self._init_gdi()
        while True:
            t0 = time.monotonic()
            with self._lock:
                if not self._running:
                    break
                want_kf = self._kf_request > self._kf_request_done
                req_target = self._kf_request
            try:
                img = self._grab()
            except Exception as exc:
                with self._lock:
                    self._last_error = repr(exc)
                    self._cond.notify_all()
                time.sleep(min(period, 0.5))
                continue

            now = time.monotonic()
            small = self._to_small(img)
            self._mask_excludes(small)
            with self._lock:
                self._screen_w, self._screen_h = img.size
                self._frame_count += 1
                self._last_capture_ts = now
                self._last_error = None

                if self._prev_small is None:
                    diff = 1.0
                else:
                    diff = _diff_ratio(self._prev_small, small)
                self._last_diff = diff
                self._prev_small = small

                changed = diff >= self.change_threshold
                if changed:
                    self._change_count += 1
                    self._last_change_ts = now
                    self._ui_state = "changing"
                else:
                    since = (now - self._last_change_ts) * 1000.0 if self._last_change_ts else self.settle_ms
                    if since >= self.settle_ms:
                        self._ui_state = "ready"
                    else:
                        self._ui_state = "settling"

                # Keyframe on: first frame, significant change since last keyframe, or explicit fresh request
                kf_due = (
                    not self._keyframes
                    or want_kf
                    or (self._prev_kf_small is None)
                    or (_diff_ratio(self._prev_kf_small, small) >= self.change_threshold * 1.5)
                )
                if kf_due:
                    jpeg, kw, kh = self._encode(img)
                    self._keyframes.append({"ts": now, "w": kw, "h": kh, "jpeg": jpeg, "diff": diff})
                    self._prev_kf_small = small
                if want_kf:
                    self._kf_request_done = max(self._kf_request_done, req_target)
                self._cond.notify_all()

            dt = time.monotonic() - t0
            sleep_for = period - dt
            if sleep_for > 0:
                time.sleep(sleep_for)

    def _grab(self):
        if self._gdi_cap is not None:
            try:
                raw, w, h = self._gdi_cap.grab_bgra()
                if Image is not None:
                    return Image.frombuffer("RGBA", (w, h), raw, "raw", "BGRA", 0, 1).convert("RGB")
            except Exception as exc:
                self._last_error = f"gdi grab failed ({exc})"
        if ImageGrab is None:
            raise RuntimeError(f"PIL unavailable: {_PIL_ERR}")
        return ImageGrab.grab(all_screens=True)

    def _to_small(self, img):
        w, h = img.size
        sw = max(16, w // self.downscale)
        sh = max(16, h // self.downscale)
        return img.resize((sw, sh)).convert("L")

    def _encode(self, img):
        w, h = img.size
        if max(w, h) > self.max_dim:
            scale = self.max_dim / float(max(w, h))
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.jpeg_quality, optimize=False)
        return buf.getvalue(), img.size[0], img.size[1]

    def look(self, fresh: bool = True, wait_ms: int = 1200, save_path: Optional[str] = None) -> Dict[str, Any]:
        """Return latest keyframe bytes + metadata. If fresh=True, triggers an immediate capture."""
        fresh_done = False
        if fresh and self._running:
            with self._lock:
                self._kf_request += 1
                target = self._kf_request
                deadline = time.monotonic() + max(0, int(wait_ms)) / 1000.0
                while time.monotonic() < deadline:
                    if self._kf_request_done >= target:
                        fresh_done = True
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self._cond.wait(timeout=min(rem, 0.05))

        st = self.state()
        data = self.latest_keyframe()
        meta: Dict[str, Any] = {
            "ok": data is not None,
            "mime": "image/jpeg",
            "bytes": len(data) if data else 0,
            "screen": st["screen"],
            "ui_state": st["ui_state"],
            "keyframe_age_ms": st["keyframe_age_ms"],
            "fresh_requested": bool(fresh),
            "fresh_delivered": fresh_done,
            "saved_to": None,
            "image_bytes": data,
        }
        if save_path and data:
            os.makedirs(os.path.dirname(os.path.abspath(save_path)), exist_ok=True)
            with open(save_path, "wb") as fh:
                fh.write(data)
            meta["saved_to"] = os.path.abspath(save_path)
        return meta

    def set_excludes(self, rects) -> None:
        """Screen rects [x,y,w,h] to ignore in the diff (widget, clock, user config)."""
        clean = []
        for r in rects or []:
            try:
                x, y, w, h = (int(v) for v in r[:4])
                if w > 0 and h > 0:
                    clean.append([x, y, w, h])
            except Exception:
                continue
        with self._lock:
            self._excludes = clean

    def add_exclude(self, rect) -> None:
        """Temporarily exclude a screen rect [x,y,w,h] (e.g. target overlay) from the diff."""
        try:
            x, y, w, h = (int(v) for v in rect[:4])
        except Exception:
            return
        if w <= 0 or h <= 0:
            return
        clean = [x, y, w, h]
        with self._lock:
            if clean not in self._overlay_excludes:
                self._overlay_excludes.append(clean)

    def remove_exclude(self, rect) -> None:
        """Remove a previously added temporary overlay exclusion rect [x,y,w,h]."""
        try:
            clean = [int(v) for v in rect[:4]]
        except Exception:
            return
        with self._lock:
            try:
                self._overlay_excludes.remove(clean)
            except ValueError:
                pass

    def clear_overlay_excludes(self) -> None:
        """Clear all temporary overlay exclusion rects."""
        with self._lock:
            self._overlay_excludes.clear()

    def _mask_excludes(self, small) -> None:
        with self._lock:
            rects = list(self._excludes) + list(self._overlay_excludes)
        if not rects or small is None:
            return
        ds = self.downscale
        sw, sh = small.size
        px = small.load()
        for x, y, w, h in rects:
            x0 = max(0, x // ds)
            y0 = max(0, y // ds)
            x1 = min(sw, (x + w + ds - 1) // ds)
            y1 = min(sh, (y + h + ds - 1) // ds)
            for yy in range(y0, y1):
                for xx in range(x0, x1):
                    px[xx, yy] = 0


_watcher: Optional[ScreenWatcher] = None
_watcher_lock = threading.Lock()


def get_watcher(start: bool = True) -> ScreenWatcher:
    global _watcher
    with _watcher_lock:
        if _watcher is None:
            _watcher = ScreenWatcher()
        if start and not _watcher.running:
            _watcher.start()
        return _watcher


def health() -> Dict[str, Any]:
    return get_watcher(start=True).state()


def status() -> Dict[str, Any]:
    return get_watcher(start=True).state()


def set_excludes(rects) -> Dict[str, Any]:
    w = get_watcher(start=False)
    w.set_excludes(rects)
    return {"ok": True, "excludes": len(rects or [])}
