"""stormrider-mcp core — a change-gated screen watcher.

The watcher captures the desktop at a fixed rate, measures what actually
changed between frames (tile diff on a downscaled grayscale copy), keeps a
small in-memory ring of keyframes, and exposes three questions any
computer-use agent needs:

    state()          where am I right now? (changing / settling / ready)
    wait_settled()   block until the UI stopped changing
    wait_change()    block until the UI changed again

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
        _fallback = os.path.join(
            _appdata, "Python", f"Python{_sys.version_info.major}{_sys.version_info.minor}", "site-packages"
        ) if _appdata else None
        if _fallback and os.path.isdir(os.path.join(_fallback, "PIL")):
            # Drop a half-imported PIL from the failed attempt, then prefer the user site.
            for _k in [k for k in list(_sys.modules) if k == "PIL" or k.startswith("PIL.")]:
                _sys.modules.pop(_k, None)
            if _fallback in _sys.path:
                _sys.path.remove(_fallback)
            _sys.path.insert(0, _fallback)
            try:
                from PIL import Image as _Image, ImageChops as _Chops, ImageGrab as _Grab
                return _Image, _Chops, _Grab, None
            except Exception as second:
                return None, None, None, second
        return None, None, None, first
    return None, None, None, None


Image, ImageChops, ImageGrab, _IMPORT_ERROR = _import_pil()


# --------------------------------------------------------------------------
# Tuning
# --------------------------------------------------------------------------

ANALYSIS_WIDTH = 320          # grayscale analysis copy width (px)
PIXEL_DELTA = 14              # |gray delta| above this counts as changed
TILE_COLS, TILE_ROWS = 16, 10
TILE_PIXEL_FRACTION = 0.04    # >= 4 % changed pixels in a tile => tile changed
CHANGE_RATIO = 0.002          # >= 0.2 % changed pixels overall => frame changed
KEYFRAME_RATIO = 0.02         # >= 2 % changed pixels => encode a new keyframe
KEYFRAME_MIN_INTERVAL = 0.25  # seconds between keyframe JPEG encodes
KEYFRAME_MAX_WIDTH = 1280
JPEG_QUALITY = 72
RING_SIZE = 3                 # keyframes kept in memory (never on disk)
DEFAULT_FPS = 10.0
IDLE_FPS = 5.0                # polling rate while the UI is settled (half the CPU)
DEFAULT_STABLE_MS = 250

_TABLE = bytes(1 if i > PIXEL_DELTA else 0 for i in range(256))


def _ms(since: float) -> float:
    return (time.perf_counter() - since) * 1000.0


class ScreenWatcher:
    """Background screen capture with change-gating and settle detection."""

    def __init__(
        self,
        fps: float = DEFAULT_FPS,
        stable_ms: int = DEFAULT_STABLE_MS,
        ring_size: int = RING_SIZE,
        analysis_width: int = ANALYSIS_WIDTH,
        capture: str = "auto",
        idle_fps: float = IDLE_FPS,
    ) -> None:
        self.fps = max(1.0, min(float(fps), 30.0))
        self.idle_fps = max(0.0, min(float(idle_fps), self.fps))
        self.stable_ms = int(stable_ms)
        self.analysis_width = int(analysis_width)
        self.capture_mode = capture  # auto | gdi | pil
        self._gdi = None
        self._engine = "starting"
        self._monitors = None

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._ring: Deque[bytes] = deque(maxlen=ring_size)
        self._is_ready = False       # captured at least one frame
        self._ui_state = "initial"   # initial | changing | settling | ready
        self._last_change: float = 0.0
        self._change_seq = 0
        self._last_ratio = 0.0
        self._last_tiles: List[List[int]] = []
        self._last_kf_ts = 0.0
        self._kf_seq = 0
        self._kf_request = 0        # bumped by look(fresh=True); served by the capture thread
        self._kf_request_done = 0
        self._changed_tiles_since = set()   # (tx, ty) union since last reset (for diff/region)
        self._excludes = []                 # screen rects [x,y,w,h] masked out of the diff
        self._tile_before = None            # (tile_key, bytes) of the previous single-tile change
        self._blinker_tiles = {}            # tile_key -> expiry ts (periodic toggles ignored)

        self._frames = 0
        self._frames_changed = 0
        self._cap_ms_ema = 0.0
        self._diff_ms_ema = 0.0
        self._achieved_fps = 0.0
        self._screen = (0, 0)
        self._last_error: Optional[str] = None

        # analysis scratch
        self._prev_small = None
        self._small_size = (0, 0)

    # -- lifecycle ---------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> "ScreenWatcher":
        if Image is None:
            raise RuntimeError(f"Pillow unavailable: {_IMPORT_ERROR}")
        if self.running:
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="stormrider-mcp", daemon=True)
        self._thread.start()
        # Wait (bounded) for the first frame so callers can immediately query.
        deadline = time.perf_counter() + 3.0
        while time.perf_counter() < deadline and not self._is_ready and self.running:
            time.sleep(0.005)
        return self

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        self._thread = None

    # -- capture loop ------------------------------------------------------

    def _init_gdi(self):
        """Try the fast GDI path. Returns a GdiCapturer or None (falls back to PIL)."""
        if self.capture_mode == "pil":
            return None
        try:
            try:
                import reflex_gdi
            except ImportError:  # loaded by file path (Hermes plugin) -> plugin dir not on sys.path
                import importlib.util as _ilu

                _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reflex_gdi.py")
                _spec = _ilu.spec_from_file_location("reflex_gdi", _p)
                reflex_gdi = _ilu.module_from_spec(_spec)  # type: ignore[union-attr]
                _spec.loader.exec_module(reflex_gdi)  # type: ignore[union-attr]

            if not reflex_gdi.available():
                raise RuntimeError("not Windows")
            reflex_gdi.set_thread_dpi_aware()
            cap = reflex_gdi.GdiCapturer()
            with self._lock:
                self._engine = "gdi"
                self._screen = (cap.width, cap.height)
                self._monitors = cap.monitors
            return cap
        except Exception as exc:
            with self._lock:
                self._engine = "pil"
                if self.capture_mode == "gdi":
                    self._last_error = f"gdi unavailable: {exc!r}"
            if self.capture_mode == "gdi":
                raise
            return None

    def _run(self) -> None:
        next_t = time.perf_counter()
        gdi = None
        try:
            gdi = self._init_gdi()
            self._gdi = gdi
            pil_mode = gdi is None
            if pil_mode:
                with self._lock:
                    self._engine = "pil"
            while not self._stop.is_set():
                t0 = time.perf_counter()
                img = None
                try:
                    if gdi is not None:
                        aw = self.analysis_width
                        ah = max(1, int(round(gdi.height * aw / max(1, gdi.width))))
                        raw = gdi.grab_small_rgb(aw, ah)
                        small = Image.frombuffer("RGB", (aw, ah), raw, "raw", "BGRX", 0, 1).convert("L")
                    else:
                        img = ImageGrab.grab(all_screens=True)
                        w, h = img.size
                        aw = self.analysis_width
                        ah = max(1, int(round(h * aw / max(1, w))))
                        small = img.convert("L").resize((aw, ah), Image.Resampling.BILINEAR)
                    small = self._mask_excludes(small)
                except Exception as exc:  # capture can fail on a locked session
                    with self._lock:
                        self._last_error = f"capture failed: {exc!r}"
                    self._stop.wait(0.2)
                    continue
                t1 = time.perf_counter()
                try:
                    frame_changed, ratio, tiles = self._analyse_small(small)
                except Exception as exc:
                    with self._lock:
                        self._last_error = f"diff failed: {exc!r}"
                    self._stop.wait(0.1)
                    continue
                t2 = time.perf_counter()
                now = time.perf_counter()
                kf_needed = False
                with self._lock:
                    self._frames += 1
                    self._cap_ms_ema = (t1 - t0) * 1000.0 if self._frames == 1 else (
                        0.9 * self._cap_ms_ema + 0.1 * (t1 - t0) * 1000.0
                    )
                    self._diff_ms_ema = (t2 - t1) * 1000.0 if self._frames == 1 else (
                        0.9 * self._diff_ms_ema + 0.1 * (t2 - t1) * 1000.0
                    )
                    if pil_mode:
                        self._screen = img.size
                    self._last_ratio = ratio
                    self._last_tiles = tiles
                    self._last_error = None
                    if self._frames == 1:
                        self._last_change = now
                        self._ui_state = "ready"
                        self._is_ready = True
                        kf_needed = True
                    elif frame_changed:
                        self._last_change = now
                        self._change_seq += 1
                        self._frames_changed += 1
                        self._ui_state = "changing"
                        for _t in tiles:
                            self._changed_tiles_since.add((_t[0], _t[1]))
                        if ratio >= KEYFRAME_RATIO:
                            kf_needed = True
                    else:
                        if self._ui_state in ("changing", "initial") and (
                            now - self._last_change
                        ) * 1000.0 >= self.stable_ms:
                            self._ui_state = "ready"
                if kf_needed:
                    try:
                        if img is None:
                            raw_full = gdi.grab_full_rgb()
                            img = Image.frombuffer(
                                "RGB", (gdi.width, gdi.height), raw_full, "raw", "BGRX", 0, 1
                            )
                        self._encode_keyframe(img, time.perf_counter())
                    except Exception as exc:
                        with self._lock:
                            self._last_error = f"keyframe failed: {exc!r}"
                # on-demand fresh keyframe (look(fresh=True)): encode one now, even if nothing changed
                with self._lock:
                    want_fresh = self._kf_request > self._kf_request_done
                if want_fresh:
                    try:
                        if img is None:
                            if gdi is not None:
                                raw_full = gdi.grab_full_rgb()
                                fresh_img = Image.frombuffer(
                                    "RGB", (gdi.width, gdi.height), raw_full, "raw", "BGRX", 0, 1
                                )
                            else:
                                fresh_img = ImageGrab.grab(all_screens=True)
                        else:
                            fresh_img = img
                        self._encode_keyframe(fresh_img, time.perf_counter())
                    except Exception as exc:
                        with self._lock:
                            self._last_error = f"fresh keyframe failed: {exc!r}"
                    with self._lock:
                        self._kf_request_done = self._kf_request
                # pace: full rate while the UI is changing, idle rate once settled
                with self._lock:
                    settled_now = self._ui_state == "ready"
                target_fps = self.idle_fps if (settled_now and self.idle_fps > 0) else self.fps
                sleep_for = (1.0 / target_fps) - (time.perf_counter() - t0)
                if sleep_for > 0:
                    self._stop.wait(sleep_for)
        except Exception as exc:
            with self._lock:
                self._last_error = f"watcher stopped: {exc!r}"
        finally:
            if gdi is not None:
                try:
                    gdi.close()
                except Exception:
                    pass
            self._gdi = None

    def set_excludes(self, rects) -> None:
        """Screen rects [x,y,w,h] to ignore in the diff (widget, clock, user config)."""
        clean = []
        for r in rects or []:
            try:
                x, y, w, h = int(r[0]), int(r[1]), int(r[2]), int(r[3])
                if w > 0 and h > 0:
                    clean.append((x, y, w, h))
            except Exception:
                continue
        with self._lock:
            self._excludes = clean

    def _mask_excludes(self, small):
        with self._lock:
            rects = list(self._excludes)
            sw, sh = self._screen
        if not rects or sw <= 0 or sh <= 0:
            return small
        try:
            from PIL import ImageDraw

            aw, ah = small.size
            sx = aw / float(sw)
            sy = ah / float(sh)
            draw = ImageDraw.Draw(small)
            for (x, y, w, h) in rects:
                x0 = max(0, int(x * sx))
                y0 = max(0, int(y * sy))
                x1 = min(aw, int((x + w) * sx) + 1)
                y1 = min(ah, int((y + h) * sy) + 1)
                if x1 > x0 and y1 > y0:
                    draw.rectangle([x0, y0, x1 - 1, y1 - 1], fill=0)
        except Exception:
            pass
        return small

    @staticmethod
    def _tile_box(key, aw: int, ah: int):
        tx, ty = key
        tw = max(1, aw // TILE_COLS)
        th = max(1, ah // TILE_ROWS)
        x0 = tx * tw
        x1 = aw if tx == TILE_COLS - 1 else x0 + tw
        y0 = ty * th
        y1 = ah if ty == TILE_ROWS - 1 else y0 + th
        return (x0, y0, x1, y1)

    def _analyse_small(self, small: "Image.Image"):  # type: ignore[name-defined]
        aw, ah = small.size
        prev = self._prev_small
        self._prev_small = small
        self._small_size = (aw, ah)
        if prev is None or prev.size != small.size:
            return True, 1.0, []
        diff = ImageChops.difference(prev, small)
        mask = diff.tobytes().translate(_TABLE)
        total = len(mask)
        changed = sum(mask)
        ratio = changed / float(total)
        frame_changed = ratio >= CHANGE_RATIO
        tiles: List[List[int]] = []
        if frame_changed:
            tw = max(1, aw // TILE_COLS)
            th = max(1, ah // TILE_ROWS)
            for ty in range(TILE_ROWS):
                y0 = ty * th
                y1 = ah if ty == TILE_ROWS - 1 else y0 + th
                row_tiles = []
                for tx in range(TILE_COLS):
                    x0 = tx * tw
                    x1 = aw if tx == TILE_COLS - 1 else x0 + tw
                    count = 0
                    for y in range(y0, y1):
                        base = y * aw
                        count += sum(mask[base + x0: base + x1])
                    if count >= TILE_PIXEL_FRACTION * (x1 - x0) * (y1 - y0):
                        row_tiles.append([tx, ty])
                tiles.extend(row_tiles)
        # Periodic single-tile toggles (blinking caret, pulsing dot) must not keep
        # the UI "changing": a change that toggles the same single tile back to its
        # previous content marks that tile as a blinker and it is ignored for 4 s.
        if frame_changed and len(tiles) == 1:
            now = time.perf_counter()
            key = (tiles[0][0], tiles[0][1])
            if now < self._blinker_tiles.get(key, 0.0):
                return False, 0.0, []
            try:
                box = self._tile_box(key, aw, ah)
                prev_bytes = prev.crop(box).tobytes()
                cur_bytes = small.crop(box).tobytes()
                tb = self._tile_before
                if tb is not None and tb[0] == key:
                    if sum(abs(a - b) for a, b in zip(tb[1], cur_bytes)) / max(1, len(cur_bytes)) <= PIXEL_DELTA:
                        self._blinker_tiles[key] = now + 4.0
                        self._tile_before = None
                        return False, 0.0, []
                self._tile_before = (key, prev_bytes)
                with self._lock:
                    self._blinker_tiles = {k: v for k, v in self._blinker_tiles.items() if v > now}
            except Exception:
                pass
        elif frame_changed:
            self._tile_before = None
        return frame_changed, ratio, tiles

    def _encode_keyframe(self, img: "Image.Image", now: float) -> None:  # type: ignore[name-defined]
        w, h = img.size
        kf = img
        if w > KEYFRAME_MAX_WIDTH:
            kf = img.resize(
                (KEYFRAME_MAX_WIDTH, max(1, int(round(h * KEYFRAME_MAX_WIDTH / w)))),
                Image.Resampling.BILINEAR,
            )
        buf = io.BytesIO()
        kf.convert("RGB").save(buf, format="JPEG", quality=JPEG_QUALITY)
        data = buf.getvalue()
        with self._lock:
            self._ring.append(data)
            self._last_kf_ts = now
            self._kf_seq += 1

    # -- queries -----------------------------------------------------------

    def state(self) -> Dict[str, Any]:
        now = time.perf_counter()
        with self._lock:
            stable_for = max(0.0, (now - self._last_change) * 1000.0) if self._last_change else 0.0
            return {
                "running": self.running,
                "ready": self._is_ready,
                "ui_state": self._ui_state,
                "settled": self._ui_state == "ready",
                "stable_for_ms": round(stable_for, 1),
                "since_change_ms": round(stable_for, 1),
                "stable_ms": self.stable_ms,
                "fps_target": self.fps,
                "fps_idle": self.idle_fps,
                "engine": self._engine,
                "frames": self._frames,
                "frames_changed": self._frames_changed,
                "change_seq": self._change_seq,
                "last_change_ratio": round(self._last_ratio, 5),
                "last_changed_tiles": self._last_tiles,
                "keyframes": len(self._ring),
                "keyframe_seq": self._kf_seq,
                "keyframe_age_ms": round(_ms(self._last_kf_ts), 1) if self._last_kf_ts else None,
                "capture_ms": round(self._cap_ms_ema, 2),
                "diff_ms": round(self._diff_ms_ema, 2),
                "screen": list(self._screen),
                "covers": ("primary" if self._engine == "gdi" else "all"),
                "monitors": self._monitors,
                "error": self._last_error,
            }

    def changed_tiles_since_reset(self, reset: bool = False):
        """Union of changed tiles (tx, ty) since the last reset (agent actions)."""
        with self._lock:
            tiles = sorted(self._changed_tiles_since)
            if reset:
                self._changed_tiles_since.clear()
        return [[t[0], t[1]] for t in tiles]

    def latest_keyframe(self) -> Optional[bytes]:
        with self._lock:
            return self._ring[-1] if self._ring else None

    def wait_settled(self, timeout_ms: int = 4000, stable_ms: Optional[int] = None) -> Dict[str, Any]:
        want = self.stable_ms if stable_ms is None else int(stable_ms)
        t0 = time.perf_counter()
        deadline = t0 + timeout_ms / 1000.0
        while True:
            st = self.state()
            if st["settled"] and st["stable_for_ms"] >= want:
                st.update({
                    "result": "settled",
                    "waited_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "stable_ms_requested": want,
                })
                return st
            if time.perf_counter() >= deadline or not self.running:
                st.update({
                    "result": "timeout",
                    "settled": False,
                    "waited_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "stable_ms_requested": want,
                })
                return st
            time.sleep(0.015)

    def wait_change(self, timeout_ms: int = 3000, since_seq: Optional[int] = None) -> Dict[str, Any]:
        t0 = time.perf_counter()
        start_seq = self.state()["change_seq"] if since_seq is None else int(since_seq)
        deadline = t0 + timeout_ms / 1000.0
        while True:
            st = self.state()
            if st["change_seq"] > start_seq:
                st.update({
                    "result": "changed",
                    "changed": True,
                    "waited_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "changes_seen": st["change_seq"] - start_seq,
                })
                return st
            if time.perf_counter() >= deadline or not self.running:
                st.update({
                    "result": "timeout",
                    "changed": False,
                    "waited_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "changes_seen": 0,
                })
                return st
            time.sleep(0.015)

    def look(self, save_path: Optional[str] = None, fresh: bool = False, wait_ms: int = 700) -> Dict[str, Any]:
        """Return metadata for the newest keyframe; optionally save it as JPEG.

        ``fresh=True`` asks the capture thread for a new keyframe right now (even
        if nothing changed) and waits up to ``wait_ms`` for it, so the caller
        never gets a stale image just because the UI is idle.

        Returns ``image_bytes`` as a private key (stripped by public helpers).
        """
        fresh_done = False
        if fresh and self.running:
            with self._lock:
                self._kf_request += 1
                target = self._kf_request
            deadline = time.perf_counter() + max(0, int(wait_ms)) / 1000.0
            while time.perf_counter() < deadline:
                with self._lock:
                    if self._kf_request_done >= target:
                        fresh_done = True
                        break
                time.sleep(0.01)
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


# --------------------------------------------------------------------------
# Process-wide singleton
# --------------------------------------------------------------------------

_watcher: Optional[ScreenWatcher] = None
_watcher_lock = threading.Lock()


def get_watcher(start: bool = True) -> ScreenWatcher:
    global _watcher
    if _watcher is None:
        with _watcher_lock:
            if _watcher is None:
                env_fps = float(os.environ.get("REFLEX_FPS", DEFAULT_FPS))
                env_stable = int(os.environ.get("REFLEX_STABLE_MS", DEFAULT_STABLE_MS))
                env_capture = os.environ.get("REFLEX_CAPTURE", "auto").strip().lower() or "auto"
                env_idle = float(os.environ.get("REFLEX_IDLE_FPS", IDLE_FPS))
                _watcher = ScreenWatcher(
                    fps=env_fps, stable_ms=env_stable, capture=env_capture, idle_fps=env_idle
                )
    if start and not _watcher.running:
        _watcher.start()
    return _watcher


def public(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Drop private/binary keys so the result is JSON-serialisable."""
    return {k: v for k, v in meta.items() if k != "image_bytes"}
