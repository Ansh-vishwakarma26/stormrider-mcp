"""stormrider-mcp CLI.

    stormrider-mcp doctor     environment + capture check
    stormrider-mcp bench      measure capture / diff cost on this machine
    stormrider-mcp selftest   prove change detection + settle detection with a Tk window
    stormrider-mcp state      one-shot watcher state
    stormrider-mcp look       save the newest keyframe JPEG
    stormrider-mcp mcp        run the MCP stdio server
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import reflex_core  # noqa: E402
import reflex_camera  # noqa: E402
import reflex_client  # noqa: E402


def cmd_doctor(args) -> int:
    print("stormrider-mcp doctor")
    print("  python      :", sys.version.split()[0], f"({sys.executable})")
    print("  platform    :", platform.platform())
    if reflex_core.Image is None:
        print("  pillow      : MISSING ->", reflex_core._IMPORT_ERROR)
        return 1
    print("  pillow      : ok ·", reflex_core.Image.__file__)
    ImageGrab = reflex_core.ImageGrab
    t0 = time.perf_counter()
    try:
        img = ImageGrab.grab(all_screens=True)
    except Exception as exc:
        print("  screen grab : FAILED ->", repr(exc))
        return 1
    grab_ms = (time.perf_counter() - t0) * 1000
    print(f"  screen      : {img.size[0]}x{img.size[1]}  ({img.mode})  grab {grab_ms:.1f} ms")
    print("  fps target  :", reflex_core.DEFAULT_FPS, "· stable_ms:", reflex_core.DEFAULT_STABLE_MS)
    print("  keyframes   : ring", reflex_core.RING_SIZE, "· max width", reflex_core.KEYFRAME_MAX_WIDTH, "px · JPEG q", reflex_core.JPEG_QUALITY)
    print("  privacy     : frames stay in memory; disk only when you pass save_path/--out")
    print("  ok")
    return 0


def cmd_bench(args) -> int:
    seconds = float(args.seconds)
    w = reflex_core.ScreenWatcher(fps=float(args.fps), stable_ms=int(args.stable_ms), capture=args.capture).start()
    if not w.state()["ready"]:
        print("watcher did not produce a frame:", w.state().get("error"))
        return 1
    time.sleep(0.4)  # settle baseline
    s0 = w.state()
    t_end = time.perf_counter() + seconds
    while time.perf_counter() < t_end:
        time.sleep(0.05)
    s1 = w.state()
    w.stop()
    frames = s1["frames"] - s0["frames"]
    changed = s1["frames_changed"] - s0["frames_changed"]
    elapsed = max(1e-6, seconds)
    out = {
        "seconds": seconds,
        "engine": s1["engine"],
        "fps_target": s1["fps_target"],
        "fps_achieved": round(frames / elapsed, 2),
        "frames": frames,
        "frames_changed": changed,
        "capture_ms_ema": s1["capture_ms"],
        "diff_ms_ema": s1["diff_ms"],
        "keyframe_seq": s1["keyframe_seq"],
        "keyframes_in_ring": s1["keyframes"],
        "screen": s1["screen"],
        "ambient_changing": not s1["settled"],
    }
    print(json.dumps(out, indent=2))
    return 0


def cmd_selftest(args) -> int:
    """Flash a Tk window on screen and verify detect -> settle on the real desktop."""
    import tkinter as tk

    w = reflex_core.ScreenWatcher(fps=10.0, stable_ms=int(args.stable_ms)).start()
    if not w.state()["ready"]:
        print("watcher did not start:", w.state().get("error"))
        return 1

    # 0.6 s idle baseline: is the desktop quiet right now?
    base0 = w.state()
    time.sleep(0.6)
    base1 = w.state()
    idle_seq = base1["change_seq"] - base0["change_seq"]

    root = tk.Tk()
    root.title("stormrider-mcp selftest")
    root.geometry("240x120+80+80")
    root.attributes("-topmost", True)
    label = tk.Label(root, text="reflex selftest", font=("Segoe UI", 14), bg="#181818", fg="#39ff14")
    label.pack(fill="both", expand=True)

    seq_before = w.state()["change_seq"]
    toggles = {"n": 0, "last": None}
    TOTAL = 8

    def toggle():
        toggles["n"] += 1
        if toggles["n"] > TOTAL:
            return
        on = toggles["n"] % 2 == 1
        label.config(bg="#39ff14" if on else "#181818", fg="#111111" if on else "#39ff14", text=f"toggle {toggles['n']}")
        root.update_idletasks()
        toggles["last"] = time.perf_counter()
        root.after(120, toggle)

    root.after(150, toggle)
    deadline = time.perf_counter() + args.timeout
    detected_at = None
    settle_after_toggle_ms = None
    t_start = time.perf_counter()
    while time.perf_counter() < deadline:
        root.update()
        st = w.state()
        if detected_at is None and st["change_seq"] > seq_before:
            detected_at = time.perf_counter()
        if toggles["n"] >= TOTAL and toggles["last"] is not None:
            if st["settled"] and st["stable_for_ms"] >= w.stable_ms:
                settle_after_toggle_ms = (time.perf_counter() - toggles["last"]) * 1000.0
                break
        time.sleep(0.008)
    root.destroy()

    out = {
        "idle_changes_in_600ms": idle_seq,
        "toggles": toggles["n"] - 1 if toggles["n"] > TOTAL else toggles["n"],
        "detected_change": detected_at is not None,
        "first_detection_after_ms": round((detected_at - t_start) * 1000.0, 1) if detected_at else None,
        "settled_after_last_toggle_ms": round(settle_after_toggle_ms, 1) if settle_after_toggle_ms is not None else None,
        "stable_ms": w.stable_ms,
        "verdict": "PASS" if (detected_at is not None and settle_after_toggle_ms is not None) else "FAIL",
    }
    print(json.dumps(out, indent=2))
    w.stop()
    return 0 if out["verdict"] == "PASS" else 1


def cmd_state(args) -> int:
    print(json.dumps(reflex_client.state(), indent=2))
    return 0


def cmd_look(args) -> int:
    t0 = time.perf_counter()
    out = Path(args.out).expanduser().resolve()
    meta = reflex_client.look(fresh=not args.cached, save_path=str(out), include_b64=False)
    meta["look_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    print(json.dumps(meta, indent=2))
    return 0


def cmd_hub(args) -> int:
    import reflex_hub

    argv = ["--port", str(args.port)] if args.port else []
    return reflex_hub.main(argv)


def cmd_camera(args) -> int:
    if args.list:
        print(json.dumps({"devices": reflex_camera.list_devices()}, indent=2))
        return 0
    out = Path(args.out).expanduser().resolve() if args.out else None
    if args.steady:
        meta = reflex_camera.capture_steady(device=args.device, save_path=str(out) if out else None, timeout_ms=args.timeout_ms)
    else:
        meta = reflex_camera.snapshot(device=args.device, save_path=str(out) if out else None)
    meta = reflex_camera.public(meta)
    print(json.dumps(meta, indent=2))
    return 0 if meta.get("ok") else 1


def cmd_widget(args) -> int:
    import reflex_widget

    argv = ["--port", str(args.port)] if args.port else []
    return reflex_widget.main(argv)


def cmd_mcp(args) -> int:
    import reflex_mcp

    reflex_mcp.serve()
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["setup"]:  # own option parser (see reflex_setup.py)
        import reflex_setup
        return reflex_setup.run(argv[1:])
    if argv[:1] == ["agent"]:
        import reflex_agent
        return reflex_agent.run(argv[1:])
    if argv[:1] == ["voice"]:
        import reflex_voice
        return reflex_voice.run(argv[1:])
    p = argparse.ArgumentParser(prog="stormrider-mcp", description="Change-gated screen watcher for computer-use agents")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("doctor", help="environment + capture check").set_defaults(fn=cmd_doctor)

    b = sub.add_parser("bench", help="measure capture/diff cost")
    b.add_argument("--seconds", type=float, default=4.0)
    b.add_argument("--fps", type=float, default=reflex_core.DEFAULT_FPS)
    b.add_argument("--stable-ms", type=int, default=reflex_core.DEFAULT_STABLE_MS)
    b.add_argument("--capture", choices=["auto", "gdi", "pil"], default="auto")
    b.set_defaults(fn=cmd_bench)

    s = sub.add_parser("selftest", help="verify change + settle detection with a flashing Tk window")
    s.add_argument("--stable-ms", type=int, default=300)
    s.add_argument("--timeout", type=float, default=8.0)
    s.set_defaults(fn=cmd_selftest)

    sub.add_parser("state", help="one-shot watcher state").set_defaults(fn=cmd_state)

    lk = sub.add_parser("look", help="save the newest keyframe JPEG")
    lk.add_argument("--out", default=str(Path.home() / "stormrider-mcp-look.jpg"))
    lk.add_argument("--cached", action="store_true", help="return the cached ring keyframe instead of a fresh capture")
    lk.set_defaults(fn=cmd_look)

    cam = sub.add_parser("camera", help="snapshot from the webcam / capture device")
    cam.add_argument("--device", default=None)
    cam.add_argument("--out", default=None)
    cam.add_argument("--list", action="store_true", help="list video capture devices and exit")
    cam.add_argument("--steady", action="store_true", help="wait until the picture stops moving")
    cam.add_argument("--timeout-ms", type=int, default=6000)
    cam.set_defaults(fn=cmd_camera)

    sub.add_parser("agent", help="let a model of your choice (OpenRouter, OpenAI, Gemini, Anthropic, Ollama) do a desktop task")
    sub.add_parser("voice", help="(WIP) talk to your PC: push-to-talk, local speech recognition, spoken answers")
    sub.add_parser("setup", help="download the local vision models (Ollama grounding model + icon detector)")
    sub.add_parser("mcp", help="run the MCP stdio server").set_defaults(fn=cmd_mcp)

    hb = sub.add_parser("hub", help="run the local hub (single watcher process, 127.0.0.1:8765)")
    hb.add_argument("--port", type=int, default=None)
    hb.set_defaults(fn=cmd_hub)

    wg = sub.add_parser("widget", help="always-on-top pill UI (hub client)")
    wg.add_argument("--port", type=int, default=None)
    wg.set_defaults(fn=cmd_widget)

    args = p.parse_args(argv)
    if not getattr(args, "fn", None):
        p.print_help()
        return 0
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
