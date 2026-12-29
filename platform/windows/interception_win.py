"""Interception-protocol Windows input backend (optional stealth mode).

Supports any driver exposing the standard ``interception.dll`` C ABI, including:
- ``Applet-LLC/OpenInputBridge`` (Windows 10/11 HVCI-compatible reimplementation)
- ``oblita/Interception`` v1.0.1 (legacy signed filter driver, requires HVCI off)

This backend is NEVER enabled automatically. Users must install their chosen
driver separately and explicitly set ``input.inject_backend: "interception"``.
When the DLL or kernel driver context is missing (for example, not installed or
blocked by Windows 11 Memory Integrity / HVCI), every operation returns an
honest ``status: "unavailable"`` payload without crashing.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from typing import Any, Callable

from .input_win import WindowsInputAdapter, _VK_MAP

# Interception constants (from interception.h)
INTERCEPTION_MAX_KEYBOARD = 10
INTERCEPTION_MAX_MOUSE = 10
INTERCEPTION_MAX_DEVICE = INTERCEPTION_MAX_KEYBOARD + INTERCEPTION_MAX_MOUSE

INTERCEPTION_MOUSE_LEFT_BUTTON_DOWN = 0x001
INTERCEPTION_MOUSE_LEFT_BUTTON_UP = 0x002
INTERCEPTION_MOUSE_RIGHT_BUTTON_DOWN = 0x004
INTERCEPTION_MOUSE_RIGHT_BUTTON_UP = 0x008
INTERCEPTION_MOUSE_MIDDLE_BUTTON_DOWN = 0x010
INTERCEPTION_MOUSE_MIDDLE_BUTTON_UP = 0x020
INTERCEPTION_MOUSE_WHEEL = 0x400
INTERCEPTION_MOUSE_HWHEEL = 0x800

INTERCEPTION_MOUSE_MOVE_RELATIVE = 0x000
INTERCEPTION_MOUSE_MOVE_ABSOLUTE = 0x001
INTERCEPTION_MOUSE_VIRTUAL_DESKTOP = 0x002

INTERCEPTION_KEY_DOWN = 0x00
INTERCEPTION_KEY_UP = 0x01
INTERCEPTION_KEY_E0 = 0x02

INTERCEPTION_FILTER_KEY_ALL = 0xFFFF
INTERCEPTION_FILTER_MOUSE_ALL = 0xFFFF

MAPVK_VK_TO_VSC = 0
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SM_CXSCREEN = 0
SM_CYSCREEN = 1

_EXTENDED_VKS = {0x25, 0x26, 0x27, 0x28, 0x2E, 0x5B, 0x5C}


class _InterceptionMouseStroke(ctypes.Structure):
    _fields_ = [
        ("state", ctypes.c_ushort),
        ("flags", ctypes.c_ushort),
        ("rolling", ctypes.c_short),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("information", ctypes.c_uint),
    ]


class _InterceptionKeyStroke(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_ushort),
        ("state", ctypes.c_ushort),
        ("information", ctypes.c_uint),
    ]


_PREDICATE_FN = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)


def _find_interception_dll(explicit_path: str = "") -> Path | None:
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    env_path = os.environ.get("VINPUT_INTERCEPTION_DLL", "").strip()
    if env_path:
        candidates.append(Path(env_path))
    which_dll = shutil.which("interception.dll")
    if which_dll:
        candidates.append(Path(which_dll))
    for base in (
        Path(r"C:\Program Files\Interception"),
        Path(r"C:\Program Files\OpenInputBridge"),
        Path(__file__).resolve().parent / "bin",
    ):
        candidates.append(base / "interception.dll")
        candidates.append(base / "x64" / "interception.dll")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


class InterceptionInputAdapter:
    """Driver-level Windows input adapter speaking the Interception C ABI."""

    backend_name = "interception"

    def __init__(
        self,
        *,
        dll_path: str = "",
        dll: Any = None,
        user32: Any = None,
        allow_unicode_fallback: bool = False,
    ) -> None:
        self._dll_path_hint = str(dll_path or "").strip()
        self._dll = dll
        self._dll_loaded_path: str | None = None
        self._load_error: str | None = None
        self._context: Any = None
        self._mouse_device: int | None = None
        self._keyboard_device: int | None = None
        self._allow_unicode_fallback = bool(allow_unicode_fallback)

        # Reuse Win32 helper for cursor position, target_pid check, and optional fallback.
        self._win_helper = WindowsInputAdapter(user32=user32)
        self._user32 = self._win_helper._user32

        self._lock = threading.RLock()
        self._intercept_active = False
        self._intercept_mode = "both"
        self._stop_event = threading.Event()
        self._hook_thread: threading.Thread | None = None

        if self._dll is not None:
            self._setup_prototypes(self._dll)

    def _setup_prototypes(self, dll: Any) -> None:
        try:
            dll.interception_create_context.argtypes = []
            dll.interception_create_context.restype = ctypes.c_void_p
            dll.interception_destroy_context.argtypes = [ctypes.c_void_p]
            dll.interception_destroy_context.restype = None
            dll.interception_is_mouse.argtypes = [ctypes.c_int]
            dll.interception_is_mouse.restype = ctypes.c_int
            dll.interception_is_keyboard.argtypes = [ctypes.c_int]
            dll.interception_is_keyboard.restype = ctypes.c_int
            dll.interception_send.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
            dll.interception_send.restype = ctypes.c_int
            dll.interception_receive.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
            dll.interception_receive.restype = ctypes.c_int
            dll.interception_wait_with_timeout.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            dll.interception_wait_with_timeout.restype = ctypes.c_int
            dll.interception_set_filter.argtypes = [ctypes.c_void_p, _PREDICATE_FN, ctypes.c_ushort]
            dll.interception_set_filter.restype = None
        except Exception:
            pass

    def _ensure_context(self) -> tuple[bool, str | None]:
        with self._lock:
            if self._context:
                return True, None
            if self._dll is None:
                if sys.platform != "win32" and not self._dll_path_hint:
                    self._load_error = "interception backend is only supported on Windows"
                    return False, self._load_error
                found = _find_interception_dll(self._dll_path_hint)
                if found is None:
                    self._load_error = (
                        "interception.dll not found; install a supported Interception/OpenInputBridge "
                        "driver or set input.interception_dll_path"
                    )
                    return False, self._load_error
                try:
                    self._dll = ctypes.CDLL(str(found))
                    self._dll_loaded_path = str(found)
                    self._setup_prototypes(self._dll)
                except OSError as exc:
                    self._load_error = f"failed to load {found}: {exc}"
                    return False, self._load_error

            try:
                ctx = self._dll.interception_create_context()
            except Exception as exc:
                self._load_error = f"interception_create_context failed: {exc}"
                return False, self._load_error

            if not ctx:
                self._load_error = (
                    "interception_create_context returned NULL "
                    "(kernel driver not running or blocked by Windows HVCI / Memory Integrity)"
                )
                return False, self._load_error

            self._context = ctx
            self._mouse_device = self._pick_device(is_mouse=True) or (INTERCEPTION_MAX_KEYBOARD + 1)
            self._keyboard_device = self._pick_device(is_mouse=False) or 1
            self._load_error = None
            return True, None

    def _pick_device(self, *, is_mouse: bool) -> int | None:
        if self._dll is None:
            return None
        fn = self._dll.interception_is_mouse if is_mouse else self._dll.interception_is_keyboard
        for dev in range(1, INTERCEPTION_MAX_DEVICE + 1):
            try:
                if int(fn(dev)):
                    return dev
            except Exception:
                continue
        return None

    def close(self) -> None:
        self.intercept_off()
        with self._lock:
            if self._context and self._dll is not None:
                try:
                    self._dll.interception_destroy_context(self._context)
                except Exception:
                    pass
            self._context = None

    def probe(self) -> dict[str, Any]:
        ok, err = self._ensure_context()
        return {
            "ok": ok,
            "status": "available" if ok else "unavailable",
            "backend": self.backend_name,
            "dll_path": self._dll_loaded_path or self._dll_path_hint or None,
            "mouse_device": self._mouse_device if ok else None,
            "keyboard_device": self._keyboard_device if ok else None,
            "error": err,
        }

    # ------------------------------------------------------------------
    # Mouse operations
    # ------------------------------------------------------------------
    def mouse_position(self) -> dict[str, Any]:
        return self._win_helper.mouse_position()

    def _to_abs_coords(self, x: int, y: int) -> tuple[int, int]:
        left, top, width, height = self._win_helper._screen_rect()
        if width <= 1 or height <= 1:
            return 0, 0
        ax = int(round(((int(x) - left) * 65535.0) / float(max(1, width - 1))))
        ay = int(round(((int(y) - top) * 65535.0) / float(max(1, height - 1))))
        return max(0, min(65535, ax)), max(0, min(65535, ay))

    def _send_mouse_stroke(self, stroke: _InterceptionMouseStroke) -> tuple[bool, str | None]:
        ok, err = self._ensure_context()
        if not ok:
            return False, err
        dev = self._mouse_device or (INTERCEPTION_MAX_KEYBOARD + 1)
        sent = int(self._dll.interception_send(self._context, dev, ctypes.byref(stroke), 1))
        if sent != 1:
            return False, f"interception_send(mouse) sent {sent}/1"
        return True, None

    def _send_key_stroke(self, stroke: _InterceptionKeyStroke) -> tuple[bool, str | None]:
        ok, err = self._ensure_context()
        if not ok:
            return False, err
        dev = self._keyboard_device or 1
        sent = int(self._dll.interception_send(self._context, dev, ctypes.byref(stroke), 1))
        if sent != 1:
            return False, f"interception_send(keyboard) sent {sent}/1"
        return True, None

    def mouse_move(self, x: int, y: int) -> dict[str, Any]:
        ax, ay = self._to_abs_coords(x, y)
        stroke = _InterceptionMouseStroke(
            state=0,
            flags=INTERCEPTION_MOUSE_MOVE_ABSOLUTE | INTERCEPTION_MOUSE_VIRTUAL_DESKTOP,
            rolling=0,
            x=ax,
            y=ay,
            information=0,
        )
        ok, err = self._send_mouse_stroke(stroke)
        if not ok:
            return {"ok": False, "status": "unavailable", "backend": self.backend_name, "error": err}
        return {"ok": True, "status": "ok", "backend": self.backend_name, "x": int(x), "y": int(y)}

    def mouse_move_path(
        self,
        points: list[Any],
        *,
        drag: bool = False,
    ) -> dict[str, Any]:
        if not points:
            return {"ok": False, "status": "error", "error": "mouse path is empty"}
        ok, err = self._ensure_context()
        if not ok:
            return {"ok": False, "status": "unavailable", "backend": self.backend_name, "error": err}
        rows: list[tuple[int, int, float]] = []
        for row in points:
            try:
                rows.append((int(round(float(row[0]))), int(round(float(row[1]))), float(row[2]) if len(row) > 2 else 0.0))
            except Exception:
                return {"ok": False, "status": "error", "error": f"invalid mouse path row: {row!r}"}
        if drag:
            self.mouse_move(rows[0][0], rows[0][1])
            down_ok, down_err = self._send_mouse_stroke(_InterceptionMouseStroke(state=INTERCEPTION_MOUSE_LEFT_BUTTON_DOWN))
            if not down_ok:
                return {"ok": False, "status": "unavailable", "backend": self.backend_name, "error": down_err}
        try:
            for px, py, delay in rows:
                res = self.mouse_move(px, py)
                if not res.get("ok"):
                    return res
                if delay > 0:
                    time.sleep(max(0.0, delay) / 1000.0)
        finally:
            if drag:
                self._send_mouse_stroke(_InterceptionMouseStroke(state=INTERCEPTION_MOUSE_LEFT_BUTTON_UP))
        return {
            "ok": True,
            "status": "ok",
            "backend": self.backend_name,
            "points": len(rows),
            "drag": bool(drag),
            "x": rows[-1][0],
            "y": rows[-1][1],
            "duration_ms": round(sum(r[2] for r in rows), 2),
        }

    def mouse_wheel(self, delta_y: int, delta_x: int = 0) -> dict[str, Any]:
        dy, dx = int(delta_y), int(delta_x)
        if dy == 0 and dx == 0:
            return {"ok": False, "status": "error", "error": "delta_y and delta_x cannot both be zero"}
        if dy:
            ok, err = self._send_mouse_stroke(_InterceptionMouseStroke(state=INTERCEPTION_MOUSE_WHEEL, rolling=dy * 120))
            if not ok:
                return {"ok": False, "status": "unavailable", "backend": self.backend_name, "error": err}
        if dx:
            ok, err = self._send_mouse_stroke(_InterceptionMouseStroke(state=INTERCEPTION_MOUSE_HWHEEL, rolling=dx * 120))
            if not ok:
                return {"ok": False, "status": "unavailable", "backend": self.backend_name, "error": err}
        return {"ok": True, "status": "ok", "backend": self.backend_name, "delta_y": dy, "delta_x": dx}

    def mouse_click(
        self,
        x: int,
        y: int,
        button: str = "left",
        *,
        restore_cursor: bool = False,
    ) -> dict[str, Any]:
        original = self.mouse_position()
        move = self.mouse_move(x, y)
        if not move.get("ok"):
            return move
        if button == "right":
            down_s, up_s = INTERCEPTION_MOUSE_RIGHT_BUTTON_DOWN, INTERCEPTION_MOUSE_RIGHT_BUTTON_UP
        elif button == "middle":
            down_s, up_s = INTERCEPTION_MOUSE_MIDDLE_BUTTON_DOWN, INTERCEPTION_MOUSE_MIDDLE_BUTTON_UP
        else:
            down_s, up_s = INTERCEPTION_MOUSE_LEFT_BUTTON_DOWN, INTERCEPTION_MOUSE_LEFT_BUTTON_UP
        ok, err = self._send_mouse_stroke(_InterceptionMouseStroke(state=down_s))
        if not ok:
            return {"ok": False, "status": "unavailable", "backend": self.backend_name, "error": err}
        ok, err = self._send_mouse_stroke(_InterceptionMouseStroke(state=up_s))
        if not ok:
            return {"ok": False, "status": "unavailable", "backend": self.backend_name, "error": err}
        if restore_cursor and original.get("ok"):
            self.mouse_move(int(original["x"]), int(original["y"]))
        return {"ok": True, "status": "ok", "backend": self.backend_name, "x": int(x), "y": int(y), "button": button}

    # ------------------------------------------------------------------
    # Keyboard operations
    # ------------------------------------------------------------------
    def _vk_to_scancode(self, vk: int) -> tuple[int, bool]:
        ext = vk in _EXTENDED_VKS
        if self._user32 is not None:
            try:
                sc = int(self._user32.MapVirtualKeyW(int(vk), MAPVK_VK_TO_VSC))
                if sc > 0:
                    return sc, ext
            except Exception:
                pass
        return int(vk), ext

    def key_press(self, scan_code: int, down: bool = True) -> dict[str, Any]:
        sc, ext = self._vk_to_scancode(int(scan_code))
        state = (INTERCEPTION_KEY_DOWN if down else INTERCEPTION_KEY_UP) | (INTERCEPTION_KEY_E0 if ext else 0)
        ok, err = self._send_key_stroke(_InterceptionKeyStroke(code=sc, state=state))
        if not ok:
            return {"ok": False, "status": "unavailable", "backend": self.backend_name, "error": err}
        return {"ok": True, "status": "ok", "backend": self.backend_name, "scan_code": int(scan_code), "down": bool(down)}

    def type_text(self, text: str) -> dict[str, Any]:
        if all(32 <= ord(ch) < 127 for ch in text):
            return self.type_ascii(text)
        if self._allow_unicode_fallback:
            res = self._win_helper.type_text(text)
            res["unicode_fallback"] = True
            return res
        return {
            "ok": False,
            "status": "unsupported",
            "backend": self.backend_name,
            "error": "interception driver injects hardware scan codes and cannot inject raw Unicode; use Wubi/IME or enable stealth_fallback",
        }

    def type_ascii(self, text: str, delay_ms: float | None = None) -> dict[str, Any]:
        ok, err = self._ensure_context()
        if not ok:
            return {"ok": False, "status": "unavailable", "backend": self.backend_name, "error": err}
        injected = 0
        for ch in text:
            mapping = self._win_helper._char_vk(ch)
            if mapping is None:
                return {
                    "ok": False,
                    "status": "unsupported",
                    "backend": self.backend_name,
                    "error": f"character {ch!r} has no virtual-key scan code mapping",
                    "injected_len": injected,
                }
            vk, shift = mapping
            if shift:
                self.key_press(0x10, down=True)
            res_d = self.key_press(vk, down=True)
            if not res_d.get("ok"):
                return res_d
            res_u = self.key_press(vk, down=False)
            if not res_u.get("ok"):
                return res_u
            if shift:
                self.key_press(0x10, down=False)
            injected += 1
            if delay_ms and delay_ms > 0:
                time.sleep(min(float(delay_ms), 2000.0) / 1000.0)
        return {"ok": True, "status": "ok", "backend": self.backend_name, "injected_len": injected}

    def key_combo(self, keys: list[str]) -> dict[str, Any]:
        ok, err = self._ensure_context()
        if not ok:
            return {"ok": False, "status": "unavailable", "backend": self.backend_name, "error": err}
        vks: list[int] = []
        for token in keys:
            vk = _VK_MAP.get(str(token).strip().lower())
            if vk is None:
                return {"ok": False, "status": "error", "error": f"unsupported key in combo: {token!r}"}
            vks.append(vk)
        for vk in vks:
            res = self.key_press(vk, down=True)
            if not res.get("ok"):
                return res
        for vk in reversed(vks):
            self.key_press(vk, down=False)
        return {"ok": True, "status": "ok", "backend": self.backend_name, "keys": list(keys)}

    # ------------------------------------------------------------------
    # Foreground safety gate & interception lifecycle
    # ------------------------------------------------------------------
    def check_target_pid(self, target_pid: int | None) -> dict[str, Any] | None:
        return self._win_helper.check_target_pid(target_pid)

    def intercept_on(
        self,
        mode: str = "both",
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_exit: Callable[[int | None], None] | None = None,
        hotkey_spec: str | None = None,
        hotkey_code: int = 51,
        hotkey_shift: bool = True,
    ) -> dict[str, Any]:
        # Keep physical input interception on Win32 hooks unless a dedicated
        # Interception filter loop is explicitly desired, so exit-hotkey safety
        # and hook heartbeat semantics remain identical.
        return self._win_helper.intercept_on(
            mode,
            on_event=on_event,
            on_exit=on_exit,
            hotkey_spec=hotkey_spec,
            hotkey_code=hotkey_code,
            hotkey_shift=hotkey_shift,
        )

    def intercept_off(self) -> dict[str, Any]:
        return self._win_helper.intercept_off()

    def intercept_status(self) -> dict[str, Any]:
        st = self._win_helper.intercept_status()
        st["backend"] = self.backend_name
        return st
