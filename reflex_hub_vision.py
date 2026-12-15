"""Hub side of the vision + motor layer (used by reflex_hub.Hub).

    find(query, window, mode)   -> screen-px bbox/point of a described element (UIA → OCR → MAI-UI + detector)
    read(window | region)       -> OCR text with screen-px line boxes
    describe(question, ...)     -> what the small VLM sees (picture content, text, state)
    check(statement, ...)       -> yes/no verification
    motor()                     -> MotorProcess (120 Hz moves in its own process, no GIL stalls)

Images are grabbed fresh at full resolution for the target window (or the whole virtual screen) and never
written to disk; password fields known from the last reflex_tree dump are blacked out before any model sees
them. Everything runs locally (Ollama on 127.0.0.1). Missing optional deps (winrt OCR, onnxruntime,
Ollama) only disable that layer; status() reports what is available.
"""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes
from typing import Any, Dict, List, Optional, Tuple

user32 = ctypes.windll.user32

TREE_FRESH_S = 3.0  # reuse the last reflex_tree dump as the UIA layer if it is this recent


def _dpi_aware() -> None:
    try:
        ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except Exception:
        pass


def window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    r = wintypes.RECT()
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:
        if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return None
    if r.right - r.left < 8 or r.bottom - r.top < 8:
        return None
    return r.left, r.top, r.right, r.bottom


def virtual_screen() -> Tuple[int, int, int, int]:
    x, y = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
    return x, y, x + user32.GetSystemMetrics(78), y + user32.GetSystemMetrics(79)


def resolve_window(window: Any) -> Tuple[Optional[int], str]:
    """'foreground' | 'screen' | hwnd | title substring -> (hwnd or None for screen, title)."""
    w = "foreground" if window in (None, "") else window
    if str(w).lower() == "screen":
        return None, "screen"
    if str(w).lower() == "foreground":
        h = int(user32.GetForegroundWindow() or 0)
    else:
        try:
            h = int(str(w), 0)
        except Exception:
            h = 0
            try:
                import reflex_tree
                _, h, _ = reflex_tree._resolve_window(w)
                h = int(h or 0)
            except Exception:
                h = 0
    if not h:
        return 0, ""
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(h, buf, 256)
    return h, buf.value


class HubVision:
    def __init__(self, hub) -> None:
        self.hub = hub
        self._rv = None
        self._rv_err = None
        self._motor = None
        self._motor_lock = threading.Lock()
        self._lock = threading.Lock()

    # -------------------------------------------------------------- engines
    def rv(self):
        if self._rv is None and self._rv_err is None:
            try:
                import reflex_vision
                self._rv = reflex_vision
            except Exception as exc:
                self._rv_err = repr(exc)
        return self._rv

    def status(self) -> Dict[str, Any]:
        rv = self.rv()
        out: Dict[str, Any] = {"vision": rv.status() if rv else f"unavailable: {self._rv_err}"}
        out["motor"] = "running" if self._motor is not None else "idle (starts on first move)"
        return out

    def warmup_async(self) -> None:
        def run():
            rv = self.rv()
            if rv:
                try:
                    res = rv.warmup()
                    self.hub.event("vision", f"warm: ocr={res.get('ocr')} det={res.get('det')} vlm={res.get('vlm')} · {res.get('ms')} ms")
                except Exception as exc:
                    self.hub.event("vision", f"warmup error: {exc!r}")
        threading.Thread(target=run, name="reflex-vision-warmup", daemon=True).start()

    def motor(self):
        with self._motor_lock:
            if self._motor is None:
                import reflex_motor
                self._motor = reflex_motor.MotorProcess(hz=120.0)
                self.hub.event("motor", "motor process started (120 Hz)")
            return self._motor

    def close(self) -> None:
        with self._motor_lock:
            if self._motor is not None:
                try:
                    self._motor.close()
                except Exception:
                    pass
                self._motor = None

    # -------------------------------------------------------------- capture
    def grab(self, window: Any = "foreground", region: Optional[List[int]] = None):
        """Fresh full-res capture. Returns (PIL image, origin(x,y), info) or (None, None, error dict)."""
        from PIL import ImageDraw, ImageGrab
        _dpi_aware()
        t0 = time.perf_counter()
        if region:
            x, y, w, h = [int(v) for v in region]
            box, title, hwnd = (x, y, x + w, y + h), "region", None
        else:
            hwnd, title = resolve_window(window)
            if hwnd == 0:
                return None, None, {"ok": False, "error": f"window not found: {window!r}"}
            if hwnd is None:
                box = virtual_screen()
            else:
                if user32.IsIconic(hwnd):
                    return None, None, {"ok": False, "error": f"window is minimized: {title!r}"}
                box = window_rect(hwnd)
                if not box:
                    return None, None, {"ok": False, "error": f"no rect for window {title!r}"}
        img = ImageGrab.grab(bbox=box, all_screens=True).convert("RGB")
        # black out password fields known from the last tree dump (screen px)
        with self.hub.lock:
            prects = list(self.hub.password_rects or [])
        if prects:
            d = ImageDraw.Draw(img)
            for px, py, pw, ph in prects:
                d.rectangle([px - box[0], py - box[1], px - box[0] + pw, py - box[1] + ph], fill=(0, 0, 0))
        info = {"window": {"title": title[:120], "hwnd": hwnd, "rect": list(box)},
                "grab_ms": round((time.perf_counter() - t0) * 1000, 1)}
        return img, (box[0], box[1]), info

    def _uia_nodes(self, origin, size) -> Optional[List[Dict[str, Any]]]:
        """Nodes of the last tree dump (if fresh) in image coordinates."""
        with self.hub.lock:
            if time.time() - self.hub.tree_ts > TREE_FRESH_S:
                return None
            recs = list(self.hub.tree_records.values())
        out = []
        for r in recs:
            n = r.get("node") or {}
            if not n.get("name") or not n.get("bbox"):
                continue
            x, y, w, h = n["bbox"]
            ix, iy = x - origin[0], y - origin[1]
            if ix < 0 or iy < 0 or ix + w > size[0] or iy + h > size[1]:
                continue
            out.append({"name": n["name"], "role": n.get("role"), "bbox": [ix, iy, w, h], "id": n.get("id")})
        return out or None

    # -------------------------------------------------------------- API
    def find(self, query: str, window: Any = "foreground", mode: str = "precise",
             use: str = "uia,ocr,vlm", region: Optional[List[int]] = None) -> Dict[str, Any]:
        rv = self.rv()
        if not rv:
            return {"ok": False, "error": f"vision unavailable: {self._rv_err}"}
        if not str(query or "").strip():
            return {"ok": False, "error": "missing query"}
        t0 = time.perf_counter()
        img, origin, info = self.grab(window, region)
        if img is None:
            return info
        uia = self._uia_nodes(origin, img.size) if "uia" in use else None
        with self._lock:  # one model query at a time (Ollama serializes anyway)
            res = rv.find(img, query, uia_nodes=uia, use=use, mode=mode)
        if res.get("ok"):
            bx, by, bw, bh = res["bbox"]
            res["bbox"] = [bx + origin[0], by + origin[1], bw, bh]
            res["point"] = [res["point"][0] + origin[0], res["point"][1] + origin[1]]
            if "vlm_point" in res.get("detail", {}):
                vp = res["detail"]["vlm_point"]
                res["detail"]["vlm_point"] = [vp[0] + origin[0], vp[1] + origin[1]]
            if res.get("source") == "uia":
                res["detail"]["id"] = next((n.get("id") for n in uia or [] if n["name"] == res["detail"].get("name")), None)
        res.update(info)
        res["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        self.hub.event("find", f"{query[:40]} → {res.get('source', 'miss')} {res.get('conf', '')} · {res['total_ms']} ms")
        return res

    def read(self, window: Any = "foreground", region: Optional[List[int]] = None) -> Dict[str, Any]:
        rv = self.rv()
        if not rv:
            return {"ok": False, "error": f"vision unavailable: {self._rv_err}"}
        img, origin, info = self.grab(window, region)
        if img is None:
            return info
        res = rv.read(img)
        for ln in res.get("lines", []):
            ln["bbox"] = [ln["bbox"][0] + origin[0], ln["bbox"][1] + origin[1], ln["bbox"][2], ln["bbox"][3]]
        res.update(info)
        return res

    def describe(self, question: str = "", window: Any = "foreground", region: Optional[List[int]] = None) -> Dict[str, Any]:
        rv = self.rv()
        if not rv:
            return {"ok": False, "error": f"vision unavailable: {self._rv_err}"}
        img, origin, info = self.grab(window, region)
        if img is None:
            return info
        with self._lock:
            res = rv.describe(img, question) if question else rv.describe(img)
        res.update(info)
        return res

    def check(self, statement: str, window: Any = "foreground", region: Optional[List[int]] = None) -> Dict[str, Any]:
        rv = self.rv()
        if not rv:
            return {"ok": False, "error": f"vision unavailable: {self._rv_err}"}
        img, origin, info = self.grab(window, region)
        if img is None:
            return info
        with self._lock:
            res = rv.check(img, statement)
        res.update(info)
        return res
