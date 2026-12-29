"""Shared application icon helpers for the GUI panels."""

from __future__ import annotations

from pathlib import Path

try:  # tkinter is optional so headless commands can import this module
    import tkinter as tk
except Exception:  # pragma: no cover - platform dependent
    tk = None  # type: ignore[assignment]


_ASSETS_DIR = Path(__file__).resolve().parent / "assets"


def default_icon_path() -> Path:
    """Return the packaged multi-resolution Windows icon."""
    return _ASSETS_DIR / "vinput.ico"


def default_png_icon_path() -> Path:
    """Return the packaged square PNG used for Tk window icons."""
    return _ASSETS_DIR / "vinput.png"


def apply_window_icon(window, icon_path: str | Path | None = None) -> None:
    """Set a Tk window/toplevel icon, preferring a PNG that works everywhere."""
    if tk is None:
        return
    ico_path = Path(icon_path) if icon_path else default_icon_path()
    png_path = ico_path.with_suffix(".png")
    if not png_path.is_file():
        png_path = default_png_icon_path()
    if png_path.is_file():
        try:
            image = tk.PhotoImage(file=str(png_path))
            window.iconphoto(True, image)
            # Tk only holds a weak reference through the image name; keep the
            # PhotoImage alive on the window object for as long as it exists.
            setattr(window, "_vinput_icon_photo", image)
            return
        except Exception:
            pass
    if ico_path.is_file():
        try:
            window.iconbitmap(str(ico_path))
        except Exception:
            pass
