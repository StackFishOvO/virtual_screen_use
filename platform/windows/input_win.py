"""Windows input injection and interception adapter using Win32 SendInput and
low-level keyboard/mouse hooks (WH_KEYBOARD_LL / WH_MOUSE_LL).

The adapter intentionally keeps every operation inside the current process: no
helper binary is required.  ``SendInput`` is used for AI-driven injection while
low-level hooks observe and (optionally) swallow physical input.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import queue
import sys
import threading
import time
from typing import Any, Callable

# Win32 constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
WM_MOUSEMOVE = 0x0200
WM_QUIT = 0x0012
PM_REMOVE = 0x0001

LLKHF_INJECTED = 0x10
LLKHF_LOWER_IL_INJECTED = 0x02
LLMHF_INJECTED = 0x01
LLMHF_LOWER_IL_INJECTED = 0x02

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008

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

_MODIFIER_VKS = {
    0x10: MOD_SHIFT, 0xA0: MOD_SHIFT, 0xA1: MOD_SHIFT,
    0x11: MOD_CONTROL, 0xA2: MOD_CONTROL, 0xA3: MOD_CONTROL,
    0x12: MOD_ALT, 0xA4: MOD_ALT, 0xA5: MOD_ALT,
    0x5B: MOD_WIN, 0x5C: MOD_WIN,
}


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


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


_LRESULT = ctypes.c_ssize_t
_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
_HOOKPROC = _WINFUNCTYPE(_LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


def _is_real_dll(obj: Any) -> bool:
    try:
        return isinstance(obj, ctypes.CDLL)
    except Exception:
        return False


class WindowsInputAdapter:
    """Win32 SendInput-backed mouse/keyboard injector and low-level hook interceptor."""

    def __init__(self, user32: Any = None) -> None:
        if user32 is not None:
            self._user32 = user32
        elif sys.platform == "win32":
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        else:
            self._user32 = None
        self._real_user32 = _is_real_dll(self._user32)
        if self._real_user32:
            self._setup_prototypes()

        self._lock = threading.RLock()
        self._intercept_active = False
        self._intercept_mode = "both"
        self._ai_control_granted = False
        self._ai_control_reason = ""

        self._hook_thread: threading.Thread | None = None
        self._emit_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._hook_ready = threading.Event()
        self._hook_error: str | None = None
        self._kb_hook: Any = None
        self._mouse_hook: Any = None
        self._kb_proc: Any = None
        self._mouse_proc: Any = None
        self._event_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._on_event: Callable[[dict[str, Any]], None] | None = None
        self._on_exit: Callable[[int | None], None] | None = None
        self._hotkey_spec: dict[str, Any] | None = None
        self._hotkey_bypass = False
        self._last_heartbeat = time.monotonic()
        self._last_move_emit = 0.0
        self._hook_started_at: float | None = None
        self._hooks_installed = False

    # ------------------------------------------------------------------
    # Prototypes / small helpers
    # ------------------------------------------------------------------
    def _setup_prototypes(self) -> None:
        u = self._user32
        try:
            u.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
            u.SendInput.restype = wintypes.UINT
            u.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
            u.SetCursorPos.restype = wintypes.BOOL
            u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            u.GetCursorPos.restype = wintypes.BOOL
            u.GetAsyncKeyState.argtypes = [ctypes.c_int]
            u.GetAsyncKeyState.restype = ctypes.c_short
            u.GetSystemMetrics.argtypes = [ctypes.c_int]
            u.GetSystemMetrics.restype = ctypes.c_int
            u.VkKeyScanW.argtypes = [wintypes.WCHAR]
            u.VkKeyScanW.restype = ctypes.c_short
            u.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
            u.MapVirtualKeyW.restype = wintypes.UINT
            u.SetWindowsHookExW.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD]
            u.SetWindowsHookExW.restype = ctypes.c_void_p
            u.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
            u.CallNextHookEx.restype = _LRESULT
            u.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
            u.UnhookWindowsHookEx.restype = wintypes.BOOL
            u.PeekMessageW.argtypes = [
                ctypes.POINTER(wintypes.MSG), ctypes.c_void_p, wintypes.UINT, wintypes.UINT, wintypes.UINT,
            ]
            u.PeekMessageW.restype = wintypes.BOOL
            u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
            u.TranslateMessage.restype = wintypes.BOOL
            u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
            u.DispatchMessageW.restype = _LRESULT
            u.GetForegroundWindow.argtypes = []
            u.GetForegroundWindow.restype = ctypes.c_void_p
            u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
            u.GetWindowThreadProcessId.restype = wintypes.DWORD
        except Exception:
            # A missing export should not make injection unusable; hooks will
            # report a clear error when started.
            pass

    def _send_inputs(self, inputs: list[_INPUT]) -> int:
        if self._user32 is None or not inputs:
            return 0
        arr = (_INPUT * len(inputs))(*inputs)
        try:
            result = self._user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))
        except Exception:
            return 0
        if isinstance(result, int):
            return result
        # Tests frequently use MagicMock without an explicit side_effect.
        return len(inputs)

    def _vk_event(self, vk: int, *, keyup: bool = False, scan_code: int | None = None) -> _INPUT:
        flags = (KEYEVENTF_SCANCODE if scan_code is not None else 0) | (KEYEVENTF_KEYUP if keyup else 0)
        return _INPUT(
            type=INPUT_KEYBOARD,
            union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0 if scan_code is not None else vk, wScan=scan_code or 0, dwFlags=flags)),
        )

    def _mouse_event(self, flags: int, *, dx: int = 0, dy: int = 0, data: int = 0) -> _INPUT:
        return _INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(dx=dx, dy=dy, mouseData=data & 0xFFFFFFFF, dwFlags=flags)))

    def _mods_current(self) -> int:
        if self._user32 is None:
            return 0
        mask = 0
        for vk, flag in _MODIFIER_VKS.items():
            try:
                if int(self._user32.GetAsyncKeyState(vk)) & 0x8000:
                    mask |= flag
            except Exception:
                continue
        return mask

    def _screen_rect(self) -> tuple[int, int, int, int]:
        """Return (left, top, width, height) for the virtual desktop."""
        if self._user32 is None:
            return (0, 0, 0, 0)
        vals: list[int] = []
        for idx, fallback in (
            (SM_XVIRTUALSCREEN, 0),
            (SM_YVIRTUALSCREEN, 0),
            (SM_CXVIRTUALSCREEN, None),
            (SM_CYVIRTUALSCREEN, None),
        ):
            try:
                value = int(self._user32.GetSystemMetrics(idx))
            except Exception:
                value = -1
            if value <= 0 and fallback is not None:
                value = fallback
            vals.append(value)
        left, top, width, height = vals
        if width <= 0:
            try:
                width = int(self._user32.GetSystemMetrics(SM_CXSCREEN))
            except Exception:
                width = 0
        if height <= 0:
            try:
                height = int(self._user32.GetSystemMetrics(SM_CYSCREEN))
            except Exception:
                height = 0
        return left, top, width, height

    # ------------------------------------------------------------------
    # Foreground safety gate (mirrors the macOS --target-pid check)
    # ------------------------------------------------------------------
    def foreground_pid(self) -> int | None:
        if not self._real_user32:
            return None
        try:
            hwnd = self._user32.GetForegroundWindow()
            if not hwnd:
                return None
            pid = wintypes.DWORD(0)
            self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return int(pid.value) or None
        except Exception:
            return None

    def check_target_pid(self, target_pid: int | None) -> dict[str, Any] | None:
        """Return a blocked response when the foreground process is not the target."""
        if target_pid is None:
            return None
        pid = self.foreground_pid()
        if pid is None:
            return {
                "ok": False,
                "status": "blocked",
                "error": "unable to determine foreground window process",
            }
        if pid != int(target_pid):
            return {
                "ok": False,
                "status": "blocked",
                "error": (
                    f"target window is not foreground "
                    f"(foreground pid {pid}, target pid {int(target_pid)})"
                ),
                "foreground_pid": pid,
                "target_pid": int(target_pid),
            }
        return None

    # ------------------------------------------------------------------
    # Mouse injection
    # ------------------------------------------------------------------
    def mouse_position(self) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        pt = wintypes.POINT()
        if not bool(self._user32.GetCursorPos(ctypes.byref(pt))):
            return {"ok": False, "status": "error", "error": "GetCursorPos failed"}
        return {"ok": True, "status": "ok", "x": int(pt.x), "y": int(pt.y)}

    def mouse_move(self, x: int, y: int) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        # SendInput (not SetCursorPos) so the synthetic move is marked injected
        # and our own low-level hook lets it through.
        left, top, width, height = self._screen_rect()
        if width > 0 and height > 0:
            nx = int(round((int(x) - left) * 65535 / max(1, width - 1)))
            ny = int(round((int(y) - top) * 65535 / max(1, height - 1)))
            nx = max(0, min(65535, nx))
            ny = max(0, min(65535, ny))
            flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
            moved = self._send_inputs([self._mouse_event(flags, dx=nx, dy=ny)]) == 1
        else:
            moved = bool(self._user32.SetCursorPos(int(x), int(y)))
        if not moved:
            return {"ok": False, "status": "error", "error": "mouse move injection failed"}
        return {"ok": True, "status": "ok", "x": int(x), "y": int(y)}

    def mouse_move_path(
        self,
        points: list[Any],
        *,
        drag: bool = False,
    ) -> dict[str, Any]:
        """Move the cursor through ``[(x, y, delay_ms), ...]``; optionally drag."""
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        if not points:
            return {"ok": False, "status": "error", "error": "mouse path is empty"}
        rows: list[tuple[int, int, float]] = []
        for row in points:
            try:
                rows.append((int(round(float(row[0]))), int(round(float(row[1]))), float(row[2]) if len(row) > 2 else 0.0))
            except Exception:
                return {"ok": False, "status": "error", "error": f"invalid mouse path row: {row!r}"}
        if drag:
            first = rows[0]
            self.mouse_move(first[0], first[1])
            sent = self._send_inputs([self._mouse_event(MOUSEEVENTF_LEFTDOWN)])
            if sent != 1:
                return {"ok": False, "status": "error", "error": "drag mouse-down injection failed"}
        try:
            for px, py, delay in rows:
                res = self.mouse_move(px, py)
                if not res.get("ok"):
                    return res
                if delay > 0:
                    time.sleep(max(0.0, delay) / 1000.0)
        finally:
            # Never leave the physical button held if an exception happened.
            if drag:
                self._send_inputs([self._mouse_event(MOUSEEVENTF_LEFTUP)])
        return {
            "ok": True,
            "status": "ok",
            "points": len(rows),
            "drag": bool(drag),
            "x": rows[-1][0],
            "y": rows[-1][1],
            "duration_ms": round(sum(r[2] for r in rows), 2),
        }

    def mouse_wheel(self, delta_y: int, delta_x: int = 0) -> dict[str, Any]:
        """Inject wheel notches (positive y = up/away, positive x = right).

        One "notch" is one detent of a standard wheel, i.e. ``WHEEL_DELTA``
        (120) in Win32 units.  It is sent as a single SendInput call.
        """
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        dy = int(delta_y)
        dx = int(delta_x)
        if dy == 0 and dx == 0:
            return {"ok": False, "status": "error", "error": "delta_y and delta_x cannot both be zero"}
        events: list[_INPUT] = []
        if dy:
            events.append(self._mouse_event(MOUSEEVENTF_WHEEL, data=dy * 120))
        if dx:
            events.append(self._mouse_event(MOUSEEVENTF_HWHEEL, data=dx * 120))
        sent = self._send_inputs(events)
        if sent != len(events):
            return {"ok": False, "status": "error", "error": f"SendInput sent {sent}/{len(events)}"}
        return {"ok": True, "status": "ok", "delta_y": dy, "delta_x": dx}

    def mouse_click(
        self,
        x: int,
        y: int,
        button: str = "left",
        *,
        restore_cursor: bool = False,
    ) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        original = self.mouse_position()
        move = self.mouse_move(x, y)
        if not move.get("ok"):
            return move
        if button == "right":
            down_flag, up_flag = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
        elif button == "middle":
            down_flag, up_flag = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
        else:
            down_flag, up_flag = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP
        sent = self._send_inputs([self._mouse_event(down_flag), self._mouse_event(up_flag)])
        if sent != 2:
            return {"ok": False, "status": "error", "error": f"SendInput sent {sent}/2"}
        if restore_cursor and original.get("ok"):
            self.mouse_move(int(original["x"]), int(original["y"]))
        return {"ok": True, "status": "ok", "x": int(x), "y": int(y), "button": button}

    # ------------------------------------------------------------------
    # Keyboard injection
    # ------------------------------------------------------------------
    def key_press(self, scan_code: int, down: bool = True) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        # Kernel / MCP callers use VK codes historically named "scan_code".
        inp = self._vk_event(int(scan_code), keyup=not down)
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
            inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wScan=code, dwFlags=KEYEVENTF_UNICODE))))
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

    def _char_vk(self, ch: str) -> tuple[int, bool] | None:
        """Map a printable ASCII char to (VK, needs_shift) using the active layout."""
        if not (32 <= ord(ch) < 127):
            return None
        if ch == " ":
            return 0x20, False
        if self._real_user32:
            try:
                res = int(self._user32.VkKeyScanW(ch))
                if res == -1:
                    return None
                vk = res & 0xFF
                shift_state = (res >> 8) & 0xFF
                if shift_state & ~0x01:
                    return None  # requires AltGr/Ctrl: fall back to Unicode
                return int(vk), bool(shift_state & 0x01)
            except Exception:
                pass
        vk = _VK_MAP.get(ch.lower())
        if vk is None:
            return None
        return vk, ch.isupper()

    def type_ascii(self, text: str, delay_ms: float | None = None) -> dict[str, Any]:
        """Type text with keyboard VK events (not Unicode), falling back per char."""
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        injected = 0
        fallback = 0
        for ch in text:
            mapping = self._char_vk(ch)
            if mapping is not None:
                vk, shift = mapping
                events: list[_INPUT] = []
                if shift:
                    events.append(self._vk_event(0x10))
                events.append(self._vk_event(vk))
                events.append(self._vk_event(vk, keyup=True))
                if shift:
                    events.append(self._vk_event(0x10, keyup=True))
                sent = self._send_inputs(events)
                if sent != len(events):
                    return {"ok": False, "status": "error", "error": f"SendInput sent {sent}/{len(events)}"}
            else:
                code = ord(ch)
                events = [
                    _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wScan=code, dwFlags=KEYEVENTF_UNICODE))),
                    _INPUT(
                        type=INPUT_KEYBOARD,
                        union=_INPUT_UNION(ki=_KEYBDINPUT(wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)),
                    ),
                ]
                sent = self._send_inputs(events)
                if sent != len(events):
                    return {"ok": False, "status": "error", "error": f"SendInput sent {sent}/{len(events)}"}
                fallback += 1
            injected += 1
            if delay_ms and delay_ms > 0:
                time.sleep(min(float(delay_ms), 2000.0) / 1000.0)
        return {
            "ok": True,
            "status": "ok",
            "injected_len": injected,
            "unicode_fallback_chars": fallback,
        }

    def key_combo(self, keys: list[str]) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        vks: list[int] = []
        for k in keys:
            vk = _VK_MAP.get(k.strip().lower())
            if vk is None:
                return {"ok": False, "status": "error", "error": f"unsupported key: {k!r}"}
            vks.append(vk)
        inputs: list[_INPUT] = [self._vk_event(vk) for vk in vks] + [self._vk_event(vk, keyup=True) for vk in reversed(vks)]
        sent = self._send_inputs(inputs)
        if sent != len(inputs):
            return {"ok": False, "status": "error", "error": f"SendInput sent {sent}/{len(inputs)}"}
        return {"ok": True, "status": "ok", "keys": list(keys)}

    # ------------------------------------------------------------------
    # Interception (hooks)
    # ------------------------------------------------------------------
    def _hotkey_event_allowed(self, vk: int) -> bool:
        if self._hotkey_bypass:
            return True
        spec = self._hotkey_spec
        if not spec:
            return False
        mod_mask = int(spec.get("mod_mask", 0))
        main_vk = int(spec.get("vk", 0))
        if vk in _MODIFIER_VKS and (_MODIFIER_VKS[vk] & mod_mask):
            return True
        if vk == main_vk:
            return (self._mods_current() & mod_mask) == mod_mask
        return False

    def set_hotkey_bypass(self, enabled: bool) -> None:
        self._hotkey_bypass = bool(enabled)

    def _enqueue(self, event: dict[str, Any]) -> None:
        self._event_queue.put(event, block=False)

    def _keyboard_callback(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            if n_code >= 0:
                kb = ctypes.cast(l_param, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                flags = int(kb.flags)
                injected = bool(flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED))
                down = w_param in (WM_KEYDOWN, WM_SYSKEYDOWN)
                vk = int(kb.vkCode)
                if not injected and self._hook_should_consume("keyboard"):
                    if self._hotkey_event_allowed(vk):
                        return int(self._user32.CallNextHookEx(None, n_code, w_param, l_param))
                    self._enqueue(
                        {
                            "ts": int(time.time() * 1000),
                            "kind": "key_down" if down else "key_up",
                            "code": vk,
                            "scan_code": int(kb.scanCode),
                            "flags": flags,
                            "shift": bool(self._mods_current() & MOD_SHIFT),
                        }
                    )
                    return 1
        except Exception:
            pass
        return int(self._user32.CallNextHookEx(None, n_code, w_param, l_param))

    def _mouse_callback(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            if n_code >= 0:
                ms = ctypes.cast(l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                flags = int(ms.flags)
                injected = bool(flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED))
                if not injected and self._hook_should_consume("mouse"):
                    x, y = int(ms.pt.x), int(ms.pt.y)
                    event: dict[str, Any] | None = None
                    if w_param == WM_MOUSEMOVE:
                        event = {"kind": "mouse_move", "x": x, "y": y, "delta_x": int(ms.mouseData), "delta_y": 0}
                        now = time.monotonic()
                        if now - self._last_move_emit < 0.008:
                            event = None
                        else:
                            self._last_move_emit = now
                    elif w_param in (WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN, WM_RBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP):
                        button = "left" if w_param in (WM_LBUTTONDOWN, WM_LBUTTONUP) else ("right" if w_param in (WM_RBUTTONDOWN, WM_RBUTTONUP) else "middle")
                        event = {
                            "kind": "mouse_click",
                            "x": x,
                            "y": y,
                            "button": button,
                            "down": w_param in (WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN),
                        }
                    elif w_param in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                        delta = int(ctypes.c_short((int(ms.mouseData) >> 16) & 0xFFFF).value)
                        event = {
                            "kind": "mouse_wheel",
                            "x": x,
                            "y": y,
                            "delta_x": delta if w_param == WM_MOUSEHWHEEL else 0,
                            "delta_y": delta if w_param == WM_MOUSEWHEEL else 0,
                        }
                    if event is not None:
                        event["ts"] = int(time.time() * 1000)
                        event["flags"] = flags
                        self._enqueue(event)
                    return 1
        except Exception:
            pass
        return int(self._user32.CallNextHookEx(None, n_code, w_param, l_param))

    def _hook_should_consume(self, kind: str) -> bool:
        if not self._intercept_active or self._hotkey_bypass:
            return False
        return self._intercept_mode in ("both", kind)

    def _emit_loop(self) -> None:
        while not self._stop_event.is_set():
            now = time.monotonic()
            if now - self._last_heartbeat >= 1.0:
                self._last_heartbeat = now
                try:
                    self._on_event and self._on_event({"kind": "heartbeat", "ts": int(time.time() * 1000)})
                except Exception:
                    pass
            try:
                event = self._event_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if event is None:
                continue
            try:
                if self._on_event:
                    self._on_event(event)
            except Exception:
                pass

    def _hook_loop(self) -> None:
        try:
            self._kb_proc = _HOOKPROC(self._keyboard_callback)
            self._mouse_proc = _HOOKPROC(self._mouse_callback)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = ctypes.c_void_p
            module = kernel32.GetModuleHandleW(None)
            self._kb_hook = self._user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kb_proc, module, 0)
            self._mouse_hook = self._user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc, module, 0)
            if not self._kb_hook or not self._mouse_hook:
                err = ctypes.get_last_error()
                # Install whichever hook succeeded so partial modes still work.
                self._hook_error = f"SetWindowsHookExW failed (GetLastError={err})"
                self._hooks_installed = bool(self._kb_hook or self._mouse_hook)
                self._hook_ready.set()
                if not self._hooks_installed:
                    self._notify_exit(1)
                    return
            else:
                self._hooks_installed = True
                self._hook_ready.set()
            self._last_heartbeat = time.monotonic()
            msg = wintypes.MSG()
            while not self._stop_event.is_set():
                while self._user32 and bool(self._user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE)):
                    if msg.message == WM_QUIT:
                        self._stop_event.set()
                        break
                    self._user32.TranslateMessage(ctypes.byref(msg))
                    self._user32.DispatchMessageW(ctypes.byref(msg))
                time.sleep(0.005)
        except Exception as exc:
            self._hook_error = str(exc)
            self._hook_ready.set()
            self._notify_exit(1)
        finally:
            if self._kb_hook:
                try:
                    self._user32.UnhookWindowsHookEx(self._kb_hook)
                except Exception:
                    pass
            if self._mouse_hook:
                try:
                    self._user32.UnhookWindowsHookEx(self._mouse_hook)
                except Exception:
                    pass
            self._kb_hook = self._mouse_hook = None
            self._hooks_installed = False
            if not self._stop_event.is_set():
                self._notify_exit(1)

    def _notify_exit(self, rc: int | None) -> None:
        self._enqueue({"kind": "intercept_stop", "reason": self._hook_error or "hook_stopped", "ts": int(time.time() * 1000)})
        callback = self._on_exit
        if callback is not None:
            threading.Thread(target=self._safe_exit, args=(callback, rc), daemon=True).start()

    @staticmethod
    def _safe_exit(callback: Callable[[int | None], None], rc: int | None) -> None:
        try:
            callback(rc)
        except Exception:
            pass

    def intercept_on(
        self,
        mode: str = "both",
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_exit: Callable[[int | None], None] | None = None,
        hotkey_spec: str | None = None,
        hotkey_code: int | None = None,
        hotkey_shift: bool | None = None,
    ) -> dict[str, Any]:
        if mode not in ("mouse", "keyboard", "both"):
            return {"ok": False, "status": "error", "error": f"invalid intercept mode: {mode}"}
        with self._lock:
            if self._intercept_active:
                return {
                    "ok": True,
                    "status": "ok",
                    "active": True,
                    "mode": self._intercept_mode,
                    "already_active": True,
                    "in_process": True,
                }
            if self._user32 is None:
                return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
            from .hotkey_win import parse_win_hotkey

            spec_text = hotkey_spec
            if spec_text is None and hotkey_code is not None:
                mods = "Shift+" if hotkey_shift else ""
                # Build a hotkey spec from a raw VK is not supported by the parser;
                # only the default Shift+Delete path is recreated.
                spec_text = f"{mods}Delete" if int(hotkey_code) == 0x2E else None
            if spec_text:
                try:
                    self._hotkey_spec = parse_win_hotkey(spec_text)
                except Exception as exc:
                    return {"ok": False, "status": "error", "error": f"invalid hotkey: {exc}"}
            else:
                self._hotkey_spec = parse_win_hotkey("Shift+Delete")
            self._intercept_mode = mode
            self._on_event = on_event
            self._on_exit = on_exit
            if not self._real_user32:
                # Unit-test / mocked user32: retain the logical state without
                # trying to install real hooks.
                self._intercept_active = True
                return {"ok": True, "status": "ok", "active": True, "mode": mode, "in_process": True, "simulated": True}
            self._intercept_active = True
            self._stop_event.clear()
            self._event_queue = queue.Queue()
            self._hook_ready.clear()
            self._hook_error = None
            self._hook_started_at = time.time()
            self._emit_thread = threading.Thread(target=self._emit_loop, name="vinput-hook-emit", daemon=True)
            self._emit_thread.start()
            self._hook_thread = threading.Thread(target=self._hook_loop, name="vinput-hook", daemon=True)
            self._hook_thread.start()
            ready = self._hook_ready.wait(2.0)
            if not ready:
                self._hook_error = "timed out installing low-level hooks"
                self._stop_event.set()
                self._intercept_active = False
                return {"ok": False, "status": "error", "error": self._hook_error}
            if not self._hooks_installed:
                self._intercept_active = False
                return {
                    "ok": False,
                    "status": "error",
                    "error": self._hook_error or "failed to install low-level hooks",
                    "mode": mode,
                }
            return {
                "ok": True,
                "status": "ok",
                "active": True,
                "mode": mode,
                "in_process": True,
                "hotkey": (self._hotkey_spec or {}).get("normalized"),
                "hook_error": self._hook_error,
            }

    def intercept_off(self) -> dict[str, Any]:
        with self._lock:
            was_active = self._intercept_active
            self._intercept_active = False
            self._stop_event.set()
            thread = self._hook_thread
            emit = self._emit_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        if emit is not None and emit is not threading.current_thread():
            emit.join(timeout=1.0)
        on_exit = self._on_exit
        if was_active and self._real_user32 and on_exit is not None:
            # Let the kernel treat this as an intentional stop.
            try:
                on_exit(0)
            except Exception:
                pass
        with self._lock:
            self._on_event = None
            self._on_exit = None
            self._hook_thread = None
            self._emit_thread = None
            return {"ok": True, "status": "ok", "active": False, "mode": self._intercept_mode, "was_active": was_active}

    def intercept_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "status": "ok",
                "active": self._intercept_active,
                "mode": self._intercept_mode,
                "in_process": True,
                "hooked": bool(self._hooks_installed),
                "hook_pid": None,
                "hook_error": self._hook_error,
                "hotkey": (self._hotkey_spec or {}).get("normalized"),
            }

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
        self.intercept_off()
        with self._lock:
            self._ai_control_granted = False
            self._ai_control_reason = ""
            return {"ok": True, "status": "reclaimed", "granted": False, "intercept_active": False}

    def ai_control_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "status": "ok",
                "granted": self._ai_control_granted,
                "reason": self._ai_control_reason,
            }
