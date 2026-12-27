"""Windows global exit hotkey: Win32 RegisterHotKey + PIN dialog.

The adapter runs the hotkey message pump in a background thread.  A trigger
shows a small Tk password dialog; a correct PIN unregisters the hotkey and
reports ``PASSWORD_OK``/``EXIT_CONFIRMED`` using the same line protocol as the
macOS ``hotkey_daemon`` so the kernel's exit flow is identical on both
platforms.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
import threading
import time
import tkinter as tk
from typing import Any, Callable

from security.password import FailureTracker, PasswordConfig, verify_password

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

WM_HOTKEY = 0x0312
HOTKEY_ID = 0x5653  # 'VS' id, mirrors the macOS daemon signature/id pair.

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


def _is_real_dll(obj: Any) -> bool:
    try:
        return isinstance(obj, ctypes.CDLL)
    except Exception:
        return False


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", _POINT),
    ]


class WindowsHotkeyAdapter:
    """Register the global exit hotkey and run the independent PIN dialog."""

    def __init__(
        self,
        user32: Any = None,
        *,
        dialog_factory: Callable[[str, float], int] | None = None,
    ) -> None:
        if user32 is not None:
            self._user32 = user32
        elif sys.platform == "win32":
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        else:
            self._user32 = None
        self._real = _is_real_dll(self._user32)
        self._dialog_factory = dialog_factory
        if self._real:
            self._setup_prototypes()
        self._lock = threading.RLock()
        self._active = False
        self._registered = False
        self._spec: str | None = None
        self._parsed: dict[str, Any] | None = None
        self._auth_file: str | None = None
        self._password_config: PasswordConfig | None = None
        self._tracker = FailureTracker()
        self._on_line: Callable[[str], None] | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._dialog_lock = threading.Lock()
        self._dialog_open = False
        self._last_error: str | None = None
        self._trigger_count = 0

    def _setup_prototypes(self) -> None:
        u = self._user32
        try:
            u.RegisterHotKey.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.UINT, wintypes.UINT]
            u.RegisterHotKey.restype = wintypes.BOOL
            u.UnregisterHotKey.argtypes = [ctypes.c_void_p, ctypes.c_int]
            u.UnregisterHotKey.restype = wintypes.BOOL
            u.PeekMessageW.argtypes = [ctypes.POINTER(_MSG), ctypes.c_void_p, wintypes.UINT, wintypes.UINT, wintypes.UINT]
            u.PeekMessageW.restype = wintypes.BOOL
            u.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            u.PostThreadMessageW.restype = wintypes.BOOL
        except Exception:
            pass

    # -- line protocol --------------------------------------------------
    def _emit(self, line: str) -> None:
        cb = self._on_line
        if cb is None:
            return
        try:
            cb(line)
        except Exception:
            pass

    def _startup_line(self, registered: bool, detail: str = "") -> None:
        if not registered:
            self._emit(f"HOTKEY_REGISTER_FAILED {detail}".strip())
            return
        assert self._parsed is not None
        self._emit(
            f"HOTKEY_REGISTERED ok key={self._parsed['normalized']} "
            f"vk=0x{int(self._parsed['vk']):02X} modifiers=0x{int(self._parsed['mod_mask']):X} status=0"
        )

    # -- registration ---------------------------------------------------
    def start(
        self,
        auth_file: str,
        spec: str,
        *,
        on_line: Callable[[str], None] | None = None,
        dialog_timeout: float = 15.0,
    ) -> dict[str, Any]:
        try:
            parsed = parse_win_hotkey(spec)
        except ValueError as exc:
            return {"ok": False, "status": "invalid_hotkey", "error": str(exc)}
        try:
            password_config = PasswordConfig.load(auth_file)
        except Exception as exc:
            return {
                "ok": False,
                "status": "auth_file_invalid",
                "error": f"cannot load auth file {auth_file}: {exc}",
            }
        with self._lock:
            if self._active:
                return {
                    "ok": True,
                    "status": "ok",
                    "active": True,
                    "hotkey": self._spec,
                    "already_active": True,
                    "in_process": True,
                    "pid": None,
                    "registered": self._registered,
                }
            self._on_line = on_line
            self._parsed = parsed
            self._spec = spec
            self._auth_file = str(auth_file)
            self._password_config = password_config
            self._tracker = FailureTracker(
                fail_limit=password_config.fail_limit,
                lock_seconds=password_config.lock_seconds,
            )
            self._dialog_timeout = float(dialog_timeout)

            if not self._real:
                self._active = True
                self._registered = False
                self._on_line = on_line
                self._startup_line(True)
                return {
                    "ok": True,
                    "status": "ok",
                    "active": True,
                    "hotkey": parsed["normalized"],
                    "already_active": False,
                    "in_process": True,
                    "pid": None,
                    "registered": False,
                    "mode": "in_process_logical",
                }

            ready = threading.Event()
            outcome: dict[str, Any] = {"ok": False}

            def _run() -> None:
                u = self._user32
                try:
                    ok = bool(u.RegisterHotKey(None, HOTKEY_ID, int(parsed["mod_mask"]) | MOD_NOREPEAT, int(parsed["vk"])))
                except Exception as exc:  # pragma: no cover - real Win32 errors
                    outcome.update({"ok": False, "error": str(exc)})
                    ready.set()
                    return
                if not ok:
                    err = 0
                    try:
                        err = int(ctypes.get_last_error())
                    except Exception:
                        pass
                    outcome.update(
                        {
                            "ok": False,
                            "status": "registration_failed",
                            "error": f"RegisterHotKey failed (winerror={err}); the hotkey may be in use by another process",
                        }
                    )
                    self._emit(f"HOTKEY_REGISTER_FAILED status={err}")
                    ready.set()
                    return
                self._registered = True
                outcome.update({"ok": True, "status": "ok"})
                ready.set()
                self._emit(f"HEARTBEAT hotkey_daemon register={parsed['normalized']}")
                last_beat = time.monotonic()
                msg = _MSG()
                while not self._stop_event.is_set():
                    try:
                        if u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                            if msg.message == WM_HOTKEY and int(msg.wParam) == HOTKEY_ID:
                                self._handle_trigger()
                    except Exception as exc:  # pragma: no cover
                        self._last_error = str(exc)
                        break
                    now = time.monotonic()
                    if now - last_beat >= 1.0:
                        last_beat = now
                        self._emit("HEARTBEAT hotkey_daemon")
                    time.sleep(0.02)
                try:
                    u.UnregisterHotKey(None, HOTKEY_ID)
                except Exception:
                    pass
                if self._registered:
                    self._emit("HOTKEY_UNREGISTERED status=0")
                self._registered = False
                with self._lock:
                    self._active = False
                    if self._thread is threading.current_thread():
                        self._thread = None

            thread = threading.Thread(target=_run, name="vscreen-hotkey", daemon=True)
            self._thread = thread
            self._stop_event.clear()
            self._active = True
            thread.start()
            ready.wait(timeout=3.0)
            if not ready.is_set():
                self._active = False
                self._stop_event.set()
                return {
                    "ok": False,
                    "status": "error",
                    "error": "hotkey registration timed out",
                    "hotkey": parsed["normalized"],
                }
            if not outcome.get("ok"):
                self._active = False
                self._stop_event.set()
                return {
                    "ok": False,
                    "status": outcome.get("status", "registration_failed"),
                    "error": outcome.get("error", "hotkey registration failed"),
                    "hotkey": parsed["normalized"],
                }
            self._startup_line(True)
            return {
                "ok": True,
                "status": "ok",
                "active": True,
                "hotkey": parsed["normalized"],
                "already_active": False,
                "in_process": True,
                "pid": None,
                "registered": True,
                "thread": thread.name,
            }

    # -- trigger + dialog ----------------------------------------------
    def _handle_trigger(self) -> None:
        parsed = self._parsed
        spec = self._spec or "?"
        if parsed is None:
            return
        with self._dialog_lock:
            if self._dialog_open:
                self._emit("HOTKEY_IGNORED dialog_already_open")
                return
            self._dialog_open = True
        self._trigger_count += 1
        try:
            if self._tracker.is_locked():
                self._emit(
                    f"HOTKEY_IGNORED locked_remaining={self._tracker.remaining_lock_seconds():.1f}s"
                )
                return
            self._emit(f"HOTKEY_TRIGGERED trigger=win32-hotkey hotkey={spec} -> launching password dialog")
            try:
                code = self._run_dialog(self._auth_file or "", self._dialog_timeout)
            except Exception as exc:
                self._emit(f"DIALOG_LAUNCH_FAILED {exc}")
                return
            if code == 0:
                self._emit("PASSWORD_OK pin_verified_uninstalling_handlers_and_restoring_input")
                self._emit("EXIT_CONFIRMED force_exit_complete")
                # Complete the "self-exiting" contract: unregister and stop.
                self._stop_event.set()
            elif code == 2:
                locked = self._tracker.record_failure()
                cfg = self._password_config
                if locked:
                    seconds = int(cfg.lock_seconds if cfg else 0)
                    limit = cfg.fail_limit if cfg else 5
                    self._emit(f"PASSWORD_WRONG FAIL_COUNT={limit} LOCKED seconds={seconds}")
                else:
                    limit = cfg.fail_limit if cfg else 5
                    self._emit(
                        f"PASSWORD_WRONG FAIL_COUNT={self._tracker.failures} limit={limit}"
                    )
                self._emit("STAYING_ACTIVE wrong_pin_interception_remains_active hotkey_still_armed")
            else:
                self._emit(f"DIALOG_CANCELLED_OR_TIMEOUT code={code} staying_active")
        finally:
            with self._dialog_lock:
                self._dialog_open = False

    def _run_dialog(self, auth_file: str, timeout: float) -> int:
        if self._dialog_factory is not None:
            return int(self._dialog_factory(auth_file, timeout))
        return self._tk_password_dialog(auth_file, timeout)

    def _tk_password_dialog(self, auth_file: str, timeout: float) -> int:
        try:
            config = PasswordConfig.load(auth_file)
        except Exception:
            return 1
        outcome: dict[str, Any] = {"code": 3, "pin": ""}
        locked = self._tracker.is_locked()
        remaining = self._tracker.remaining_lock_seconds() if locked else 0.0

        root = tk.Tk()
        root.title("VInput 退出验证")
        root.attributes("-topmost", True)
        root.resizable(False, False)
        frame = tk.Frame(root, padx=18, pady=14)
        frame.pack()
        if locked:
            tk.Label(frame, text=f"已锁定，请 {remaining:.0f} 秒后重试").pack(pady=(0, 8))
        else:
            tk.Label(
                frame,
                text=f"输入 {config.password_length} 位 PIN 以退出虚拟屏控制\n热键: {self._spec}",
                justify="center",
            ).pack(pady=(0, 8))
            pin_var = tk.StringVar()
            entry = tk.Entry(frame, textvariable=pin_var, show="*", width=18, justify="center", font=("Segoe UI", 16))
            entry.pack(pady=(0, 8))
            entry.focus_set()
            status_var = tk.StringVar(value="")

            def submit() -> None:
                value = pin_var.get().strip()
                if not value:
                    status_var.set("请输入 PIN")
                    return
                if not verify_password(value, config):
                    outcome.update({"code": 2, "pin": value})
                    root.destroy()
                    return
                outcome.update({"code": 0, "pin": value})
                root.destroy()

            def cancel() -> None:
                outcome["code"] = 3
                root.destroy()

            tk.Label(frame, textvariable=status_var, fg="#c0392b").pack(pady=(0, 6))
            btns = tk.Frame(frame)
            btns.pack()
            tk.Button(btns, text="确认", width=10, command=submit).pack(side="left", padx=4)
            tk.Button(btns, text="取消", width=10, command=cancel).pack(side="left", padx=4)
            root.bind("<Return>", lambda _e: submit())
            root.bind("<Escape>", lambda _e: cancel())
            entry.focus_force()
            root.protocol("WM_DELETE_WINDOW", cancel)
        root.after(max(1, int(timeout * 1000)), lambda: (outcome.update({"code": 3}), root.destroy()) if root.winfo_exists() else None)
        try:
            root.grab_set()
        except Exception:
            pass
        try:
            root.mainloop()
        except Exception:
            try:
                root.destroy()
            except Exception:
                pass
            return 1
        return int(outcome.get("code", 3))

    # -- lifecycle ------------------------------------------------------
    def stop(self) -> dict[str, Any]:
        with self._lock:
            was_active = self._active
            self._stop_event.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            self._active = False
            self._registered = False
            self._thread = None
            self._on_line = None
            return {
                "ok": True,
                "status": "ok" if was_active else "not_running",
                "active": False,
                "was_active": was_active,
            }

    def status(self) -> dict[str, Any]:
        with self._lock:
            thread_alive = self._thread is not None and self._thread.is_alive()
            return {
                "ok": True,
                "status": "ok",
                "active": bool(self._active) and (thread_alive or not self._real),
                "registered": bool(self._registered),
                "hotkey": self._spec,
                "in_process": True,
                "pid": None,
                "thread_alive": thread_alive,
                "trigger_count": self._trigger_count,
                "last_error": self._last_error,
                "mode": "in_process" if self._real else "in_process_logical",
            }
