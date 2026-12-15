"""stormrider-mcp — optional Hermes Agent plugin (same tools as the MCP server).

Thin client of the local hub (single watcher process): every tool call goes to
127.0.0.1:8765 via reflex_client; the hub is started on demand.

Tools: reflex_state, reflex_wait_settled, reflex_wait_change, reflex_look,
reflex_tree, reflex_act, reflex_find, reflex_read, reflex_describe, reflex_check,
reflex_control, reflex_camera.
Hook:  pre_llm_call — webcam intent detection.
Slash: /reflex [status|stop|resume]
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parents[2]  # repo root (engine files)
_TOOLSET = "reflex"


def _load(filename: str, alias: str):
    # Always execute fresh: Hermes' plugin reload re-runs register(ctx) in the
    # same process, and a cached module would keep serving stale code.
    full = f"_stormrider_{alias}"
    spec = importlib.util.spec_from_file_location(full, _HERE / filename)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {filename} from {_HERE}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full] = mod
    spec.loader.exec_module(mod)
    return mod


def _default_jpeg_path() -> str:
    d = Path(tempfile.gettempdir()) / "stormrider-mcp"
    d.mkdir(parents=True, exist_ok=True)
    return str(d / "look.jpg")


def _default_camera_path() -> str:
    d = Path(tempfile.gettempdir()) / "stormrider-mcp"
    d.mkdir(parents=True, exist_ok=True)
    return str(d / "camera.jpg")


def register(ctx):
    # Stop a watcher thread left over from a plugin version that ran a local watcher.
    _old_core = sys.modules.get("_stormrider_core")
    if _old_core is not None:
        try:
            _w = getattr(_old_core, "_watcher", None)
            if _w is not None:
                _w.stop()
        except Exception:
            pass
    client = _load("reflex_client.py", "client")
    camera = _load("reflex_camera.py", "camera")
    schemas = _load("reflex_schemas.py", "schemas").by_name()

    def _dumps(obj):
        return json.dumps(obj, ensure_ascii=False)

    # ---- tools -----------------------------------------------------------

    def handle_state(params, **kwargs):
        return _dumps(client.state())

    def handle_wait_settled(params, **kwargs):
        timeout = int(params.get("timeout_ms", 4000) or 4000)
        stable = params.get("stable_ms")
        return _dumps(client.wait_settled(timeout, int(stable) if stable is not None else None))

    def handle_wait_change(params, **kwargs):
        timeout = int(params.get("timeout_ms", 3000) or 3000)
        res = client.wait_change(timeout)
        save = params.get("save_path")
        if save and res.get("changed"):
            res["saved_to"] = client.look(fresh=False, save_path=save, include_b64=False).get("saved_to")
        return _dumps(res)

    def handle_look(params, **kwargs):
        fresh = params.get("fresh", True)
        save = params.get("save_path") or _default_jpeg_path()
        meta = client.look(fresh=True if fresh is None else bool(fresh), save_path=save,
                           region=params.get("region"), include_b64=False)
        meta["note"] = "Keyframe saved as JPEG; inspect it with a vision-capable tool."
        return _dumps(meta)

    def handle_tree(params, **kwargs):
        return _dumps(client.tree(
            window=params.get("window", "foreground") or "foreground",
            max_depth=int(params.get("max_depth", 6) or 6),
            max_nodes=int(params.get("max_nodes", 200) or 200),
        ))

    def handle_control(params, **kwargs):
        action = str(params.get("action") or "status").lower()
        if action == "status":
            st = client.state()
            hub = st.get("hub") or {}
            return _dumps({"ok": True, "mode": hub.get("mode"), "hub": hub, "ui_state": st.get("ui_state"),
                           "pending_confirms": hub.get("pending_confirms")})
        return _dumps(client.control(action, wait_ms=int(params.get("wait_ms") or 0)))

    def handle_act(params, **kwargs):
        return _dumps(client.act({k: v for k, v in (params or {}).items() if v is not None}))

    def handle_find(params, **kwargs):
        return _dumps(client.find(str(params.get("query") or ""), params.get("window", "foreground") or "foreground",
                                  str(params.get("mode") or "precise"), params.get("region")))

    def handle_read(params, **kwargs):
        return _dumps(client.read(params.get("window", "foreground") or "foreground", params.get("region")))

    def handle_describe(params, **kwargs):
        return _dumps(client.describe(str(params.get("question") or ""),
                                      params.get("window", "foreground") or "foreground", params.get("region")))

    def handle_check(params, **kwargs):
        return _dumps(client.check(str(params.get("statement") or ""),
                                   params.get("window", "foreground") or "foreground", params.get("region")))

    def handle_camera(params, **kwargs):
        save = params.get("save_path") or _default_camera_path()
        if params.get("steady"):
            meta = camera.capture_steady(
                device=params.get("device"),
                save_path=save,
                timeout_ms=int(params.get("timeout_ms", 6000) or 6000),
            )
        else:
            meta = camera.snapshot(device=params.get("device"), save_path=save)
        meta = camera.public(meta)
        meta["note"] = "Webcam frame saved as JPEG; inspect it with a vision-capable tool to read or describe it."
        return _dumps(meta)

    handlers = {
        "reflex_state": handle_state,
        "reflex_wait_settled": handle_wait_settled,
        "reflex_wait_change": handle_wait_change,
        "reflex_tree": handle_tree,
        "reflex_control": handle_control,
        "reflex_act": handle_act,
        "reflex_find": handle_find,
        "reflex_read": handle_read,
        "reflex_describe": handle_describe,
        "reflex_check": handle_check,
        "reflex_look": handle_look,
        "reflex_camera": handle_camera,
    }

    def _wrap(fn):
        def _safe(params, **kw):
            try:
                return fn(params, **kw)
            except Exception as exc:
                return _dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return _safe

    for name, schema in schemas.items():
        if name in handlers:
            ctx.register_tool(name=name, toolset=_TOOLSET, schema=schema, handler=_wrap(handlers[name]))

    # ---- pre_llm_call: react when the user brings the camera up ----------
    def on_pre_llm_call(user_message="", **kwargs):
        try:
            import os as _os

            if _os.environ.get("REFLEX_CAMERA_AUTO", "1").strip() in ("0", "false", "off", "no"):
                return None
            hit = camera.camera_intent(user_message)
            if not hit:
                return None
            d = Path(tempfile.gettempdir()) / "stormrider-mcp"
            d.mkdir(parents=True, exist_ok=True)
            shot = str(d / f"intent-{int(time.time() * 1000)}.jpg")
            meta = camera.public(camera.snapshot(save_path=shot))
            if not meta.get("ok"):
                return {"context": f"[stormrider-mcp] Camera intent ({hit!r}) detected, but no webcam frame: {meta.get('error')}"}
            return {
                "context": (
                    f"[stormrider-mcp] The user's message hints at the camera ({hit!r}). "
                    f"A fresh webcam frame was captured automatically and saved at: {shot} "
                    f"({meta.get('width')}x{meta.get('height')}, {meta.get('ms')} ms). "
                    "Inspect that image with your vision tool and act on what it shows; call "
                    "reflex_camera with steady=true if you need a sharper still of a hand-held object."
                )
            }
        except Exception:
            return None

    if hasattr(ctx, "register_hook"):
        ctx.register_hook("pre_llm_call", on_pre_llm_call)

    # ---- slash command: /reflex [status|stop|resume] ---------------------

    def _cmd(args="", **kwargs):
        arg = (args or "").strip().lower()
        try:
            if arg in ("stop", "resume"):
                res = client.control(arg, source="user")  # typed by the user in chat
                return f"reflex: {res.get('mode')}" + ("" if res.get("ok") else f" ({res.get('error')})")
            st = client.state()
        except Exception as exc:
            return f"reflex: hub error — {exc}"
        hub = st.get("hub") or {}
        return (
            f"reflex: {hub.get('mode', '?')} · {st.get('ui_state')} · engine {st.get('engine')} · "
            f"stable {st.get('stable_for_ms', 0):.0f} ms · frames {st.get('frames')} (changed {st.get('frames_changed')}) · "
            f"capture {st.get('capture_ms')} ms · diff {st.get('diff_ms')} ms · screen {st.get('screen', [0, 0])[0]}x{st.get('screen', [0, 0])[1]}"
        )

    if hasattr(ctx, "register_command"):
        ctx.register_command("reflex", _cmd, "Reflex hub status: /reflex [status|stop|resume]")
