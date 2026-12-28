#!/usr/bin/env python3
"""Show a topmost test countdown, then optionally run a test command.

The overlay is intentionally simple (Python Tkinter, no extra dependencies)
and is meant for development/testing runs only.  It exists so the user can
visually tell when an automated screen or input test is about to start.

Examples:
    python scripts/test_countdown.py
    python scripts/test_countdown.py --seconds 10 -- python -m unittest discover -s tests -v
    python scripts/test_countdown.py --seconds 10 -- python -m unittest tests.test_core -v
"""

from __future__ import annotations

import argparse
import math
import subprocess
import sys
import time


def _run_overlay(seconds: float, title: str, message: str) -> bool:
    """Display the Tkinter countdown.  Returns False if no display is available."""
    try:
        import tkinter as tk
    except Exception:
        return False

    try:
        root = tk.Tk()
    except tk.TclError:
        return False

    try:
        root.title(title)
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-alpha", 0.94)
        except tk.TclError:
            pass

        bg = "#0d1117"
        border = "#2ea043"
        heading_fg = "#8b949e"
        count_fg = "#3fb950"
        message_fg = "#f0f6fc"
        note_fg = "#7d8590"

        width, height = 620, 190
        screen_width = root.winfo_screenwidth()
        x = max(0, (screen_width - width) // 2)
        y = 72

        root.configure(bg=bg)
        root.geometry(f"{width}x{height}+{x}+{y}")
        root.deiconify()
        root.lift()
        root.update_idletasks()

        panel = tk.Frame(root, bg=bg, highlightthickness=2, highlightbackground=border)
        panel.pack(fill="both", expand=True)

        tk.Label(panel, text=title, bg=bg, fg=heading_fg, font=("Microsoft YaHei UI", 12, "bold")).pack(pady=(10, 0))
        count_label = tk.Label(panel, text="", bg=bg, fg=count_fg, font=("Consolas", 42, "bold"))
        count_label.pack(pady=(0, 0))
        message_label = tk.Label(panel, text=message, bg=bg, fg=message_fg, font=("Microsoft YaHei UI", 16, "bold"))
        message_label.pack()
        tk.Label(panel, text="倒计时结束后自动开始，请留意屏幕变化", bg=bg, fg=note_fg, font=("Microsoft YaHei UI", 10)).pack(pady=(2, 8))

        deadline = time.monotonic() + max(0.0, seconds)
        last_number: int | None = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            number = max(1, int(math.ceil(remaining)))
            if number != last_number:
                count_label.configure(text=str(number))
                last_number = number
            root.update()
            time.sleep(min(0.05, max(0.0, remaining)))  # type: ignore[name-defined]

        count_label.configure(text="START")
        message_label.configure(text="测试开始")
        root.update()
        time.sleep(0.15)
        root.destroy()
        return True
    except Exception:
        try:
            root.destroy()
        except Exception:
            pass
        return False


def _fallback_countdown(seconds: float, title: str, message: str) -> None:
    """Text fallback for headless runs (and for logging test starts)."""
    print(f"[countdown] {title}: {message} ({max(0.0, seconds):.0f}s)")
    sys.stdout.flush()
    deadline = time.monotonic() + max(0.0, seconds)
    last: int | None = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        number = max(1, int(math.ceil(remaining)))
        if number != last:
            print(f"[countdown] {number}...")
            sys.stdout.flush()
            last = number
        time.sleep(min(0.25, max(0.0, remaining)))
    print("[countdown] START")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=10.0, help="countdown seconds (default: 10)")
    parser.add_argument("--title", default="VINPUT 测试倒计时", help="overlay heading")
    parser.add_argument("--message", default="测试将在倒计时结束后开始", help="overlay message")
    parser.add_argument("--no-gui", action="store_true", help="print countdown instead of showing the overlay")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="optional command after '--' to run after the countdown")
    args = parser.parse_args(argv)

    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]

    shown = False
    if not args.no_gui:
        shown = _run_overlay(max(0.0, args.seconds), args.title, args.message)
    if not shown:
        _fallback_countdown(max(0.0, args.seconds), args.title, args.message)

    if command:
        print(f"[countdown] starting test command: {' '.join(command)}", flush=True)
        return subprocess.call(command)
    print("[countdown] complete", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
