"""stormrider-mcp tree — compact UI Automation dump (visible elements, stable ids).

Uses the ``uiautomation`` package (comtypes based). Returns a small JSON-ready
tree for the given window:

    {"ok": true, "window": {"title": "...", "hwnd": 123},
     "count": 42, "elapsed_ms": 85, "truncated": false,
     "nodes": [{"id": "e3", "role": "Button", "name": "Senden", "value": "",
                "bbox": [x, y, w, h], "enabled": true, "focused": false}, ...],
     "password_rects": [[x, y, w, h], ...]}

The hub keeps the COM control objects behind the ids so reflex_act(id=...)
can use UIA patterns (Invoke / Value.SetValue / Toggle / SelectionItem)
before falling back to synthetic clicks at the bbox centre.
"""

from __future__ import annotations

import time
from collections import deque
from typing import Any, Dict, List, Tuple

_SKIP_IF_NAMELESS = {"Pane", "Group", "Custom", "Unknown", "Image", "Thumb"}


def available() -> bool:
    try:
        import uiautomation  # noqa: F401
        return True
    except Exception:
        return False


def _role(ctrl) -> str:
    try:
        r = ctrl.ControlTypeName or ""
        if r.endswith("Control"):
            r = r[: -len("Control")]
        return r or "Unknown"
    except Exception:
        return "Unknown"


def _bbox(ctrl):
    try:
        r = ctrl.BoundingRectangle
        x, y = int(r.left), int(r.top)
        w, h = int(r.right) - x, int(r.bottom) - y
        if w <= 0 or h <= 0:
            return None
        return [x, y, w, h]
    except Exception:
        return None


def _resolve_window(window: Any):
    """Return (root_control, hwnd, title) for 'foreground' or an hwnd."""
    import ctypes

    import uiautomation as auto

    if window in (None, "foreground"):
        try:
            hwnd = int(ctypes.windll.user32.GetForegroundWindow())
        except Exception:
            hwnd = 0
        if not hwnd:
            return None, None, ""
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return None, hwnd, ""
        try:
            title = (root.Name or "").strip()
        except Exception:
            title = ""
        return root, hwnd, title

    try:
        hwnd = int(str(window), 0)
    except Exception:
        hwnd = None
    if hwnd is None:
        # title substring, e.g. "Paint" / "*Paint*" -> first visible top-level window whose name contains it
        needle = str(window).strip().strip("*").lower()
        try:
            import ctypes
            from ctypes import wintypes

            found = []
            u32 = ctypes.windll.user32

            @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
            def _cb(h, _lp):
                if not u32.IsWindowVisible(h) or u32.IsIconic(h):
                    return True
                cloaked = ctypes.c_int(0)  # hidden UWP / other-desktop windows report visible but are cloaked
                ctypes.windll.dwmapi.DwmGetWindowAttribute(h, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
                if cloaked.value:
                    return True
                buf = ctypes.create_unicode_buffer(512)
                u32.GetWindowTextW(h, buf, 512)
                t = buf.value.lower()
                if needle and needle in t:
                    # rank: exact title > title ends with " - needle" (app suffix) > other; z-order breaks ties
                    rank = 0 if t == needle else 1 if t.endswith("- " + needle) else 2
                    found.append((rank, len(found), int(h), buf.value))
                return True

            u32.EnumWindows(_cb, 0)  # top-most first, so len(found) keeps z-order
            if found:
                hwnd = min(found)[2]
            else:
                return None, None, ""
        except Exception:
            return None, None, ""
    root = auto.ControlFromHandle(hwnd)
    if root is None:
        return None, hwnd, ""
    try:
        title = (root.Name or "").strip()
    except Exception:
        title = ""
    return root, hwnd, title


def dump(window: Any = "foreground", max_depth: int = 6, max_nodes: int = 200,
         include_values: bool = True) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Return (public_result, records) where records maps id -> {"ctrl", "node"}."""
    t0 = time.perf_counter()
    if not available():
        return {"ok": False, "error": "uiautomation not installed", "nodes": [], "password_rects": []}, {}
    import uiautomation as auto

    try:
        root, hwnd, title = _resolve_window(window)
    except Exception as exc:
        return {"ok": False, "error": f"window resolve failed: {exc!r}", "nodes": [], "password_rects": []}, {}
    if root is None:
        return {"ok": False, "error": "no window found", "nodes": [], "password_rects": []}, {}

    max_depth = max(1, min(int(max_depth), 20))
    max_nodes = max(10, min(int(max_nodes), 1000))

    nodes: List[Dict[str, Any]] = []
    records: Dict[str, Any] = {}
    password_rects: List[List[int]] = []
    truncated = False
    queue: deque = deque([(root, 0)])
    seen_handles = set()

    while queue:
        ctrl, depth = queue.popleft()
        if depth > 0 and len(nodes) >= max_nodes:
            truncated = True
            break
        if depth > 0:
            try:
                offscreen = bool(ctrl.IsOffscreen)
            except Exception:
                offscreen = False
            if not offscreen:
                role = _role(ctrl)
                name = ""
                try:
                    name = (ctrl.Name or "").strip()
                except Exception:
                    pass
                name = name[:120]
                bbox = _bbox(ctrl)
                add = bool(bbox) and not (role in _SKIP_IF_NAMELESS and not name)
                if add:
                    is_pwd = False
                    if role in ("Edit", "Document"):
                        try:
                            is_pwd = bool(ctrl.IsPassword())
                        except Exception:
                            is_pwd = False
                    value = ""
                    if include_values and role in ("Edit", "Document", "ComboBox", "Spinner", "Slider"):
                        try:
                            v = ctrl.GetValuePattern().Value
                            if v:
                                value = "••••••" if is_pwd else str(v).strip()[:160]
                        except Exception:
                            pass
                    enabled = True
                    focused = False
                    try:
                        enabled = bool(ctrl.IsEnabled)
                    except Exception:
                        pass
                    try:
                        focused = bool(ctrl.HasKeyboardFocus())
                    except Exception:
                        pass
                    nid = f"e{len(nodes) + 1}"
                    node: Dict[str, Any] = {
                        "id": nid, "role": role, "name": name, "bbox": bbox,
                        "enabled": enabled, "focused": focused,
                    }
                    if value:
                        node["value"] = value
                    nodes.append(node)
                    records[nid] = {"ctrl": ctrl, "node": node, "is_password": is_pwd}
                    if is_pwd and bbox:
                        password_rects.append(bbox)
        if depth < max_depth:
            try:
                kids = ctrl.GetChildren()
            except Exception:
                kids = []
            for k in kids:
                queue.append((k, depth + 1))

    try:
        if hasattr(root, "SetFocus") and window in (None, "foreground"):
            pass
    except Exception:
        pass

    elapsed = round((time.perf_counter() - t0) * 1000.0, 1)
    result = {
        "ok": True,
        "window": {"title": title[:120], "hwnd": hwnd},
        "count": len(nodes),
        "truncated": truncated,
        "elapsed_ms": elapsed,
        "nodes": nodes,
        "password_rects": password_rects,
    }
    return result, records
