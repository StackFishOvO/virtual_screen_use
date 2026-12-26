"""Windows input injection and interception adapter using Win32 SendInput / GetCursorPos."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
import threading
from typing import Any

# Win32 constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

SM_CXSCREEN = 0
SM_CYSCREEN = 1

_VK_MAP: dict[str, int] = {
    "ctrl": 0x11, "control": 0x11,
    "alt": 0x12, "option": 0x12,
    "shift": 0x10,
    "cmd": 0x5B, "command": 0x5B, "meta": 0x5B, "win": 0x5B,
    "enter": 0x0D, "return": 0x0D,
    "esc": 0x1B, "escape": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08, "delete": 0x2E,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
}
for _c in "abcdefghijklmnopqrstuvwxyz":
    _VK_MAP[_c] = ord(_c.upper())
for _d in "0123456789":
    _VK_MAP[_d] = ord(_d)
for _f in range(1, 13):
    _VK_MAP[f"f{_f}"] = 0x70 + (_f - 1)


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


class WindowsInputAdapter:
    """Win32 SendInput-backed mouse/keyboard injector and intercept state tracker."""

    def __init__(self, user32: Any = None) -> None:
        if user32 is not None:
            self._user32 = user32
        elif sys.platform == "win32":
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        else:
            self._user32 = None
        self._lock = threading.RLock()
        self._intercept_active = False
        self._intercept_mode = "both"
        self._ai_control_granted = False
        self._ai_control_reason = ""

    def _send_inputs(self, inputs: list[_INPUT]) -> int:
        if self._user32 is None:
            return 0
        arr = (_INPUT * len(inputs))(*inputs)
        return int(self._user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT)))

    def mouse_position(self) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        pt = wintypes.POINT()
        ok = bool(self._user32.GetCursorPos(ctypes.byref(pt)))
        if not ok:
            return {"ok": False, "status": "error", "error": "GetCursorPos failed"}
        return {"ok": True, "status": "ok", "x": int(pt.x), "y": int(pt.y)}

    def mouse_move(self, x: int, y: int) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        ok = bool(self._user32.SetCursorPos(int(x), int(y)))
        if not ok:
            return {"ok": False, "status": "error", "error": "SetCursorPos failed"}
        return {"ok": True, "status": "ok", "x": int(x), "y": int(y)}

    def mouse_click(self, x: int, y: int, button: str = "left") -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        self.mouse_move(x, y)
        if button == "right":
            down_flag, up_flag = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
        else:
            down_flag, up_flag = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP
        down = _INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=down_flag)))
        up = _INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=up_flag)))
        sent = self._send_inputs([down, up])
        if sent != 2:
            return {"ok": False, "status": "error", "error": f"SendInput sent {sent}/2"}
        return {"ok": True, "status": "ok", "x": int(x), "y": int(y), "button": button}

    def key_press(self, scan_code: int, down: bool = True) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        flags = KEYEVENTF_SCANCODE | (0 if down else KEYEVENTF_KEYUP)
        inp = _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wScan=int(scan_code), dwFlags=flags)))
        sent = self._send_inputs([inp])
        if sent != 1:
            return {"ok": False, "status": "error", "error": "SendInput key_press failed"}
        return {"ok": True, "status": "ok", "scan_code": int(scan_code), "down": bool(down)}

    def type_text(self, text: str) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        inputs: list[_INPUT] = []
        for ch in text:
            code = ord(ch)
            inputs.append(
                _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wScan=code, dwFlags=KEYEVENTF_UNICODE)))
            )
            inputs.append(
                _INPUT(
                    type=INPUT_KEYBOARD,
                    union=_INPUT_UNION(ki=_KEYBDINPUT(wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)),
                )
            )
        if not inputs:
            return {"ok": True, "status": "ok", "injected_len": 0}
        sent = self._send_inputs(inputs)
        if sent != len(inputs):
            return {"ok": False, "status": "error", "error": f"SendInput sent {sent}/{len(inputs)}"}
        return {"ok": True, "status": "ok", "injected_len": len(text)}

    def key_combo(self, keys: list[str]) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        vks: list[int] = []
        for k in keys:
            vk = _VK_MAP.get(k.strip().lower())
            if vk is None:
                return {"ok": False, "status": "error", "error": f"unsupported key: {k!r}"}
            vks.append(vk)
        inputs: list[_INPUT] = [
            _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, dwFlags=0)))
            for vk in vks
        ] + [
            _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, dwFlags=KEYEVENTF_KEYUP)))
            for vk in reversed(vks)
        ]
        sent = self._send_inputs(inputs)
        if sent != len(inputs):
            return {"ok": False, "status": "error", "error": f"SendInput sent {sent}/{len(inputs)}"}
        return {"ok": True, "status": "ok", "keys": list(keys)}

    def intercept_on(self, mode: str = "both") -> dict[str, Any]:
        with self._lock:
            self._intercept_active = True
            self._intercept_mode = mode
            return {"ok": True, "status": "ok", "active": True, "mode": mode}

    def intercept_off(self) -> dict[str, Any]:
        with self._lock:
            self._intercept_active = False
            return {"ok": True, "status": "ok", "active": False, "mode": self._intercept_mode}

    def intercept_status(self) -> dict[str, Any]:
        with self._lock:
            return {"ok": True, "status": "ok", "active": self._intercept_active, "mode": self._intercept_mode}

    def request_ai_control(self, reason: str = "", auto_approve: bool = False) -> dict[str, Any]:
        """Request mouse/keyboard control for AI; optionally auto-approve in headless/test mode."""
        with self._lock:
            self._ai_control_reason = reason
            if auto_approve:
                self._ai_control_granted = True
            return {
                "ok": True,
                "status": "granted" if self._ai_control_granted else "pending_user_approval",
                "granted": self._ai_control_granted,
                "reason": reason,
            }

    def release_ai_control(self) -> dict[str, Any]:
        with self._lock:
            self._ai_control_granted = False
            self._ai_control_reason = ""
            return {"ok": True, "status": "ok", "granted": False}

    def reclaim_control(self) -> dict[str, Any]:
        """Forcefully reclaim mouse/keyboard control back to the user (hotkey equivalent)."""
        with self._lock:
            self._ai_control_granted = False
            self._intercept_active = False
            return {"ok": True, "status": "reclaimed", "granted": False, "intercept_active": False}

    def ai_control_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "status": "ok",
                "granted": self._ai_control_granted,
                "reason": self._ai_control_reason,
            }
