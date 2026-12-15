"""stormrider-mcp client — talks to the single local hub (127.0.0.1:8765).

Every consumer (Hermes plugin, MCP server, widget, CLI) uses this module so
there is exactly ONE watcher process: the hub. If the hub is not running,
``ensure_hub()`` spawns it detached and waits until /health answers.

All requests carry the per-user token from %LOCALAPPDATA%\\stormrider-mcp\\token
(created on first use) so random local web pages or apps cannot grab the screen.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

VERSION = "0.3.0"
DEFAULT_PORT = int(os.environ.get("REFLEX_HUB_PORT", "8765"))


def config_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("TMPDIR") or tempfile.gettempdir()
    d = Path(base) / "stormrider-mcp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def token_path() -> Path:
    return config_dir() / "token"


def get_or_create_token() -> str:
    p = token_path()
    try:
        return p.read_text(encoding="utf-8").strip()
    except Exception:
        pass
    tok = secrets.token_urlsafe(24)
    try:
        with open(p, "x", encoding="utf-8") as fh:
            fh.write(tok)
        return tok
    except FileExistsError:
        return p.read_text(encoding="utf-8").strip()
    except Exception:
        try:
            p.write_text(tok, encoding="utf-8")
        except Exception:
            pass
        return tok


class HubError(RuntimeError):
    pass


def _base(port: Optional[int] = None) -> str:
    return f"http://127.0.0.1:{int(port or DEFAULT_PORT)}"


def _request(method: str, path: str, body: Optional[Dict[str, Any]] = None,
             params: Optional[Dict[str, Any]] = None, timeout: float = 5.0,
             port: Optional[int] = None) -> bytes:
    url = _base(port) + path
    if params:
        clean = {k: v for k, v in params.items() if v is not None}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "X-Reflex-Token": get_or_create_token(),
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            detail = json.loads(raw).get("error") or raw[:300].decode("utf-8", "replace")
        except Exception:
            detail = raw[:300].decode("utf-8", "replace")
        raise HubError(f"HTTP {exc.code}: {detail}") from None
    except Exception as exc:
        raise HubError(f"hub unreachable at {_base(port)}: {exc}") from None


def _json(method: str, path: str, **kw) -> Dict[str, Any]:
    raw = _request(method, path, **kw)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise HubError(f"bad hub response: {raw[:200]!r}") from exc


def hub_alive(port: Optional[int] = None, timeout: float = 0.6) -> bool:
    try:
        raw = _request("GET", "/health", timeout=timeout, port=port)
        return json.loads(raw.decode("utf-8")).get("name") == "stormrider-mcp"
    except Exception:
        return False


def ensure_hub(port: Optional[int] = None, spawn: bool = True, wait_s: float = 10.0) -> int:
    """Return the hub port, starting the hub process if it is not running."""
    p = int(port or DEFAULT_PORT)
    if hub_alive(p):
        return p
    if not spawn:
        raise HubError("hub is not running")
    get_or_create_token()
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "reflex_hub.py")
    # the vision layer needs extra deps (winrt OCR, onnxruntime, PIL/numpy/cv2): REFLEX_HUB_PYTHON can point the
    # hub at an interpreter that has them, independent of whichever client (Hermes, MCP, CLI) starts it
    py = os.environ.get("REFLEX_HUB_PYTHON") or ""
    if not py:  # a repo-local venv (set up with the vision extras) wins over the caller's interpreter
        venv = os.path.join(here, ".venv", "Scripts" if os.name == "nt" else "bin",
                            "python.exe" if os.name == "nt" else "python")
        py = venv if os.path.isfile(venv) else sys.executable
    if os.name == "nt":
        # a venv's python.exe is a launcher: detached, the real interpreter behind it opens a visible console
        # window (which also shows up in screenshots). pythonw.exe never creates one.
        pyw = os.path.join(os.path.dirname(py), "pythonw.exe")
        if os.path.basename(py).lower() == "python.exe" and os.path.isfile(pyw):
            py = pyw
    cmd = [py, script, "--port", str(p)]
    flags = 0
    for name in ("DETACHED_PROCESS", "CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP"):
        flags |= int(getattr(subprocess, name, 0) or 0)
    def _spawn(f: int) -> None:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=f, close_fds=True)

    try:
        # uvx / some MCP clients run us inside a Windows job object that kills every child when the client exits.
        # The hub is shared by all agents and must outlive any one of them: break away from the job if allowed.
        breakaway = int(getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)) if os.name == "nt" else 0
        try:
            _spawn(flags | breakaway)
        except OSError:
            _spawn(flags)  # the job forbids breakaway: the hub then lives as long as this client
    except Exception as exc:
        raise HubError(f"could not spawn hub: {exc}") from None
    deadline = time.perf_counter() + wait_s
    while time.perf_counter() < deadline:
        if hub_alive(p, timeout=0.8):
            return p
        time.sleep(0.12)
    raise HubError("hub did not become ready in time")


# --------------------------------------------------------------------------
# Convenience wrappers (call ensure_hub first)
# --------------------------------------------------------------------------

def health(port: Optional[int] = None) -> Dict[str, Any]:
    return _json("GET", "/health", port=ensure_hub(port), timeout=2.0)


def state(port: Optional[int] = None) -> Dict[str, Any]:
    return _json("GET", "/state", port=ensure_hub(port), timeout=4.0)


def wait_settled(timeout_ms: int = 4000, stable_ms: Optional[int] = None, port: Optional[int] = None) -> Dict[str, Any]:
    return _json("GET", "/wait_settled", params={"timeout_ms": int(timeout_ms), "stable_ms": stable_ms},
                 port=ensure_hub(port), timeout=timeout_ms / 1000.0 + 4.0)


def wait_change(timeout_ms: int = 3000, port: Optional[int] = None) -> Dict[str, Any]:
    return _json("GET", "/wait_change", params={"timeout_ms": int(timeout_ms)},
                 port=ensure_hub(port), timeout=timeout_ms / 1000.0 + 4.0)


def look(fresh: bool = True, save_path: Optional[str] = None, region: Optional[str] = None,
         include_b64: bool = True, port: Optional[int] = None) -> Dict[str, Any]:
    return _json("GET", "/look", params={
        "fresh": 1 if fresh else 0,
        "save_path": save_path,
        "region": region,
        "b64": 1 if include_b64 else 0,
    }, port=ensure_hub(port), timeout=6.0)


def look_jpeg(fresh: bool = True, port: Optional[int] = None) -> bytes:
    return _request("GET", "/look.jpg", params={"fresh": 1 if fresh else 0},
                    port=ensure_hub(port), timeout=6.0)


def events(port: Optional[int] = None) -> List[Dict[str, Any]]:
    return _json("GET", "/events", port=ensure_hub(port), timeout=2.0).get("events", [])


def post_event(kind: str, text: str, port: Optional[int] = None) -> Dict[str, Any]:
    return _json("POST", "/event", body={"kind": kind, "text": text}, port=ensure_hub(port), timeout=2.0)


def tree(window: str = "foreground", max_depth: int = 6, max_nodes: int = 200, port: Optional[int] = None) -> Dict[str, Any]:
    return _json("GET", "/tree", params={"window": str(window), "max_depth": int(max_depth), "max_nodes": int(max_nodes)},
                 port=ensure_hub(port), timeout=20.0)


def act(body: Dict[str, Any], port: Optional[int] = None) -> Dict[str, Any]:
    """POST /act — one action through the safety gate; waits for settle + diff."""
    timeout = 12.0 + (40.0 if body.get("target") else 0.0) + float(body.get("confirm_timeout_s", 20) or 20) + float(body.get("settle_timeout_ms", 2000) or 2000) / 1000.0
    return _json("POST", "/act", body=body, port=ensure_hub(port), timeout=timeout)


def control(action: str, port: Optional[int] = None, source: str = "agent", wait_ms: int = 0) -> Dict[str, Any]:
    """source='user' only for things the user triggers directly (widget, /reflex command, CLI)."""
    return _json("POST", "/control", body={"action": action, "source": source, "wait_ms": int(wait_ms or 0)},
                 port=ensure_hub(port), timeout=3.0 + int(wait_ms or 0) / 1000.0)


def shutdown(port: Optional[int] = None) -> Dict[str, Any]:
    return _json("POST", "/shutdown", body={}, port=port or DEFAULT_PORT, timeout=2.0)


# ---- vision layer (find / read / describe / check) -------------------------

def vision_status(port: Optional[int] = None) -> Dict[str, Any]:
    return _json("GET", "/vision", port=ensure_hub(port), timeout=5.0)


def find(query: str, window: str = "foreground", mode: str = "precise", region=None,
         port: Optional[int] = None) -> Dict[str, Any]:
    return _json("POST", "/find", body={"query": query, "window": window, "mode": mode, "region": region},
                 port=ensure_hub(port), timeout=40.0)


def read(window: str = "foreground", region=None, port: Optional[int] = None) -> Dict[str, Any]:
    return _json("POST", "/read", body={"window": window, "region": region}, port=ensure_hub(port), timeout=20.0)


def describe(question: str = "", window: str = "foreground", region=None, port: Optional[int] = None) -> Dict[str, Any]:
    return _json("POST", "/describe", body={"question": question, "window": window, "region": region},
                 port=ensure_hub(port), timeout=60.0)


def check(statement: str, window: str = "foreground", region=None, port: Optional[int] = None) -> Dict[str, Any]:
    return _json("POST", "/check", body={"statement": statement, "window": window, "region": region},
                 port=ensure_hub(port), timeout=40.0)
