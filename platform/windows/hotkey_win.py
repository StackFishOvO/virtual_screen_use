"""Windows global hotkey parser and daemon state adapter."""

from __future__ import annotations

import threading
from typing import Any

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008

_WIN_VK: dict[str, int] = {
    "backspace": 0x08, "delete": 0x2E, "return": 0x0D, "enter": 0x0D,
    "escape": 0x1B, "esc": 0x1B, "space": 0x20, "tab": 0x09,
}
for _c in "abcdefghijklmnopqrstuvwxyz":
    _WIN_VK[_c] = ord(_c.upper())
for _d in "0123456789":
    _WIN_VK[_d] = ord(_d)
for _f in range(1, 13):
    _WIN_VK[f"f{_f}"] = 0x70 + (_f - 1)


def parse_win_hotkey(spec: str) -> dict[str, Any]:
    """Parse ``Ctrl+Alt+Shift+Q`` into Windows RegisterHotKey modifiers and VK code."""
    tokens = [t.strip().lower() for t in spec.split("+") if t.strip()]
    if not tokens:
        raise ValueError(f"empty hotkey specification: {spec!r}")
    key_token = tokens[-1]
    if key_token not in _WIN_VK:
        raise ValueError(f"unsupported hotkey key: {key_token!r} in {spec!r}")
    mod_mask = 0
    mods: list[str] = []
    for token in tokens[:-1]:
        if token in ("ctrl", "control"):
            norm, flag = "ctrl", MOD_CONTROL
        elif token in ("alt", "option"):
            norm, flag = "alt", MOD_ALT
        elif token == "shift":
            norm, flag = "shift", MOD_SHIFT
        elif token in ("cmd", "command", "meta", "win"):
            norm, flag = "win", MOD_WIN
        else:
            raise ValueError(f"unsupported hotkey modifier: {token!r} in {spec!r}")
        mod_mask |= flag
        if norm not in mods:
            mods.append(norm)
    return {
        "key": key_token,
        "vk": _WIN_VK[key_token],
        "mod_mask": mod_mask,
        "modifiers": mods,
        "normalized": "+".join([*mods, key_token]),
    }


class WindowsHotkeyAdapter:
    """Manages Windows exit hotkey registration state."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._active = False
        self._spec: str | None = None
        self._parsed: dict[str, Any] | None = None

    def start(self, spec: str) -> dict[str, Any]:
        parsed = parse_win_hotkey(spec)
        with self._lock:
            self._active = True
            self._spec = spec
            self._parsed = parsed
            return {"ok": True, "status": "ok", "active": True, "hotkey": parsed["normalized"]}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._active = False
            return {"ok": True, "status": "ok", "active": False}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"ok": True, "status": "ok", "active": self._active, "hotkey": self._spec}
