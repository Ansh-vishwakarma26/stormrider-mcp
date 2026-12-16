"""Tool schemas shared by the MCP server and the optional Hermes plugin."""

from __future__ import annotations

from typing import Any, Dict, List


def _schema(name: str, description: str, properties: Dict[str, Any], required: List[str] | None = None) -> Dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": required or [],
        },
    }


SCHEMAS: List[Dict[str, Any]] = [
    _schema(
        "reflex_state",
        "Instant look at the local screen watcher: is the UI changing or settled (stable for N ms), "
        "how much changed, where, timing stats. No screenshot is taken by this call — the background "
        "watcher is already running.",
        {},
    ),
    _schema(
        "reflex_wait_settled",
        "Block until the screen has stopped changing (no change for stable_ms, default 250 ms) or the "
        "timeout expires. Use after any click/type/scroll/navigation instead of a blind sleep, then "
        "take a screenshot to see the result. Returns immediately if the UI is already settled.",
        {
            "timeout_ms": {"type": "integer", "description": "Max time to wait (default 4000)", "minimum": 50, "maximum": 60000},
            "stable_ms": {"type": "integer", "description": "Quiet period required to call it settled (default 250)", "minimum": 20, "maximum": 10000},
        },
    ),
    _schema(
        "reflex_wait_change",
        "Block until something on screen changes (animation finished, page loaded, dialog appeared) "
        "or the timeout expires. Optionally returns the newest keyframe as a JPEG path.",
        {
            "timeout_ms": {"type": "integer", "description": "Max time to wait (default 3000)", "minimum": 50, "maximum": 60000},
            "save_path": {"type": "string", "description": "Optional path to save the newest keyframe JPEG"},
        },
    ),
    _schema(
        "reflex_act",
        "Perform ONE UI action, then return the settled result + a short diff (no follow-up reflex_look needed). "
        "Actions: click | double_click | right_click | type | hotkey | scroll | drag | focus_window | launch. "
        "launch app='Paint' starts an app via the Start menu and returns once its window is in front "
        "(hwnd, title) - use it instead of win/type/enter. "
        "Targets: an id from the last reflex_tree call (preferred: UIA patterns Invoke/Value.SetValue/Toggle/Select, "
        "fallback SendInput at bbox centre) or x,y screen pixels (physical px). "
        "type uses text (+ optional id), hotkey uses keys ('ctrl+s'), scroll uses direction+amount, "
        "drag uses from:[x,y] + to:[x,y] (+duration_ms, button held through interpolated moves). "
        "target: describe the element instead of giving id/x,y (works in ANY app, also without a UIA tree): "
        "visible text ('Speichern', 'Weiter zur Zahlung') or a visual description for icons ('Papierkorb-Symbol', "
        "'blue play button top left'); the hub finds it (reflex_find) and acts only if confidence ≥ min_conf (0.6). "
        "move / path (points:[[x,y],…], hold=true draws/drags along them; strokes:[[[x,y],…],…] draws several lines in "
        "one call; with target='Zeichenfläche' the coordinates are fractions 0..1 of that element's box, so a drawing "
        "lands on the canvas without knowing pixels) and click/drag run on a 120 Hz motor with "
        "smooth human-like moves. "
        "Every call passes the safety layer: user input pauses, 2x Esc stops, risky labels (Senden/Löschen/Kaufen/"
        "Bezahlen/Send/Delete/Buy/Pay) or risky=true need a Ja/Nein confirmation in the widget (timeout = No).",
        {
            "action": {"type": "string", "enum": ["click", "double_click", "right_click", "type", "hotkey", "scroll", "drag", "move", "path", "focus_window", "launch"]},
            "app": {"type": "string", "description": "launch: app name as typed into the Start menu ('Paint', 'Rechner')"},
            "strokes": {"type": "array", "items": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}}, "description": "path: several polylines drawn one after another (button released between them)"},
            "target": {"type": "string", "description": "describe what to act on (text or visual description); alternative to id / x,y"},
            "window": {"type": "string", "description": "where to look for target: 'foreground' (default), 'screen', hwnd or title substring. For type/hotkey: the window the keys must go to - the hub focuses it first and refuses (blocked: wrong_window) if it cannot. Recommended for every type/hotkey."},
            "min_conf": {"type": "number", "description": "minimum find confidence to act on a target (default 0.6)"},
            "points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}, "description": "polyline for action=path: screen px, or fractions 0..1 of target's box when target is given"},
            "hold": {"type": "boolean", "description": "path: hold the left button (draw/drag) - default true"},
            "speed": {"type": "number", "description": "path speed px/s (default 1200)"},
            "id": {"type": "string", "description": "element id from the last reflex_tree call"},
            "x": {"type": "number", "description": "screen x (physical px)"},
            "y": {"type": "number", "description": "screen y (physical px)"},
            "text": {"type": "string", "description": "text for action=type"},
            "keys": {"type": "string", "description": "key combo for action=hotkey, e.g. 'ctrl+s'"},
            "direction": {"type": "string", "description": "scroll direction: up|down"},
            "amount": {"type": "integer", "description": "scroll steps"},
            "from": {"type": "array", "items": {"type": "number"}, "description": "drag start [x,y]"},
            "to": {"type": "array", "items": {"type": "number"}, "description": "drag end [x,y]"},
            "duration_ms": {"type": "integer", "description": "drag duration (default 500)"},
            "risky": {"type": "boolean", "description": "force a confirmation prompt"},
            "hwnd": {"type": "integer", "description": "target window for focus_window (or pass window=<title>)"},
        },
        ["action"],
    ),
    _schema(
        "reflex_do",
        "Run a short PLAN in one call, in real time: each step goes through the same find -> 120 Hz motor -> "
        "settle path and safety gate as reflex_act. Use it whenever you already know the next steps "
        "(e.g. typing a number on a keypad, filling a form, a known menu path) instead of one reflex_act per step. "
        "Steps (objects, one key each): {\"click\": \"<label or description>\"}, {\"double_click\": …}, "
        "{\"right_click\": …}, {\"type\": \"text\"}, {\"hotkey\": \"ctrl+s\"}, {\"scroll\": \"down\"}, "
        "{\"wait_ms\": 300}, {\"check\": \"<positive statement that should be true, e.g. the display shows 1081>\"}, {\"read\": true}, or a full "
        "reflex_act argument object {\"action\": …}. Stops at the first failed step (not found, low confidence, "
        "blocked, check false) and returns what happened so far. Typing/hotkeys go to the foreground window: "
        "click into the right window first.",
        {
            "steps": {"type": "array", "items": {"type": "object"}, "description": "the plan, max 40 steps"},
            "window": {"type": "string", "description": "where to look for click targets and checks: 'foreground' (default), 'screen', title substring"},
            "min_conf": {"type": "number", "description": "minimum find confidence for click targets (default 0.6)"},
        },
        ["steps"],
    ),
    _schema(
        "reflex_find",
        "Locate an element on screen by DESCRIPTION, in any app (also Electron/Qt/canvas/games where reflex_tree is "
        "empty): visible text ('Speichern', 'Gutscheincode einlösen') or, for icons, what it LOOKS like "
        "('Zahnrad-Symbol', 'rotes X oben rechts', 'Lupe in der Werkzeugleiste') - visual descriptions work better "
        "than tooltip names. Returns screen-px bbox + point + conf (≥0.7: ~85 % right; lower: verify) + source "
        "(uia | ocr | vlm+det). Local and fast: text ~50 ms, icons ~300 ms. To act on it in one step use "
        "reflex_act with target=… instead.",
        {
            "query": {"type": "string", "description": "what to find: text or visual description"},
            "window": {"type": "string", "description": "'foreground' (default), 'screen', a hwnd, or a title substring"},
            "mode": {"type": "string", "enum": ["precise", "fast"], "description": "precise (default, zoom pass, ~300 ms) or fast (~170 ms)"},
            "region": {"type": "array", "items": {"type": "number"}, "description": "optional [x,y,w,h] screen px to search in"},
        },
        ["query"],
    ),
    _schema(
        "reflex_read",
        "Read the text of a window or screen region with local OCR (~40-70 ms): full text plus every line with its "
        "screen-px box. Use it to read content that the UIA tree does not expose (documents, images, canvas, video, "
        "remote desktops) instead of a screenshot.",
        {
            "window": {"type": "string", "description": "'foreground' (default), 'screen', a hwnd, or a title substring"},
            "region": {"type": "array", "items": {"type": "number"}, "description": "optional [x,y,w,h] screen px"},
        },
    ),
    _schema(
        "reflex_describe",
        "Ask the local vision model about the screen: what is in a picture, which state a UI is in, what a chart "
        "shows (~0.3-1 s, nothing leaves the machine). Pass a question or get a short description incl. visible "
        "text. Use a region to focus on one image/area.",
        {
            "question": {"type": "string", "description": "optional question, e.g. 'Was zeigt das Diagramm?'"},
            "window": {"type": "string", "description": "'foreground' (default), 'screen', a hwnd, or a title substring"},
            "region": {"type": "array", "items": {"type": "number"}, "description": "optional [x,y,w,h] screen px"},
        },
    ),
    _schema(
        "reflex_check",
        "Yes/no check of the screen with the local vision model, e.g. after an action: 'Ein Speichern-Dialog ist "
        "offen', 'Die Datei wurde gespeichert', 'Ein Fehler wird angezeigt'. Returns answer true/false.",
        {
            "statement": {"type": "string", "description": "statement to verify"},
            "window": {"type": "string", "description": "'foreground' (default), 'screen', a hwnd, or a title substring"},
            "region": {"type": "array", "items": {"type": "number"}, "description": "optional [x,y,w,h] screen px"},
        },
        ["statement"],
    ),
    _schema(
        "reflex_control",
        "Hub control for the safety layer. 'resume' after the user touched mouse/keyboard (mode paused_by_user): "
        "pass wait_ms (e.g. 10000) - it returns as soon as the user has been idle 1.5 s; don't call it in a loop. "
        "A kill switch (mode stopped: user pressed Esc twice / widget Stop) can NOT be lifted by the agent - stop "
        "and tell the user. 'stop' triggers the kill switch, 'status' returns mode / pending confirms.",
        {"action": {"type": "string", "enum": ["resume", "stop", "status"]},
         "wait_ms": {"type": "integer", "description": "resume: wait up to this long for the user to be idle (max 30000)",
                     "minimum": 0, "maximum": 30000}},
        ["action"],
    ),
    _schema(
        "reflex_tree",
        "Compact UI Automation tree of a window (visible elements only, ≤200 nodes): "
        "[{id, role, name, value, bbox, enabled, focused}]. PREFER THIS OVER reflex_look: it is text, "
        "cheap and precise, and ids can be passed to reflex_act (click id=…). Use reflex_look only when "
        "the tree is empty or insufficient (canvas, games, custom-drawn UIs). window: 'foreground' (default), a hwnd, or a title substring like 'Paint'. "
        "Password fields are shown as '••••••'.",
        {
            "window": {"type": "string", "description": "'foreground' (default), a window handle (hwnd), or a window-title substring (e.g. 'Paint')"},
            "max_depth": {"type": "integer", "description": "max tree depth (default 6)", "minimum": 1, "maximum": 20},
            "max_nodes": {"type": "integer", "description": "max nodes returned (default 200)", "minimum": 10, "maximum": 1000},
        },
    ),
    _schema(
        "reflex_look",
        "Get the screen as a JPEG keyframe: by default only the CHANGED region since the last action "
        "(bbox of changed tiles + margin; full frame if nothing changed) and a FRESH capture on demand "
        "(waits up to ~0.7 s). The reply says which monitors are covered ('covers': 'primary' for GDI, "
        "'all' for PIL) and includes the region used. No file is written unless save_path is given "
        "(Hermes plugin: saved to temp by default so the vision tool can read it). Under MCP the image is "
        "returned as an image block alongside the metadata. Use reflex_tree first; image only if the tree "
        "is empty or insufficient (canvas, games).",
        {
            "save_path": {"type": "string", "description": "Where to write the JPEG (optional)"},
            "fresh": {"type": "boolean", "description": "Capture a new frame now instead of returning the cached one (default true)"},
            "region": {"type": "string", "description": "'changed' (default): bbox of changed tiles since last action with margin; 'full'; or 'x,y,w,h' in screen px"},
        },
    ),
    _schema(
        "reflex_camera",
        "Take a photo from the local webcam / HDMI capture device (ffmpeg dshow) and return it as a JPEG "
        "path (MCP: also as an image block). Call this whenever the user holds something up, says 'look at "
        "this' / 'schau mal hier' / 'ich zeig dir was', mentions the camera, or wants a handwritten list, "
        "whiteboard, label or bill read, digitized or described. Use steady=true when a hand-held object "
        "should be captured sharp: it waits until consecutive frames stop moving.",
        {
            "device": {"type": "string", "description": "Camera device name (default: REFLEX_CAMERA env or first device)"},
            "save_path": {"type": "string", "description": "Where to write the JPEG (default: a temp file)"},
            "steady": {"type": "boolean", "description": "Wait for a still picture (hand-held paper) before returning (default false)"},
            "timeout_ms": {"type": "integer", "description": "Max wait for steady=true (default 6000)", "minimum": 300, "maximum": 20000},
        },
    ),
]


def by_name() -> Dict[str, Dict[str, Any]]:
    return {s["name"]: s for s in SCHEMAS}
