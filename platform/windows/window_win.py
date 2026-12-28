"""Windows foreground-window helpers used by the video stream activity log.

The stream reports context (title / process), not input content.  All failures
are returned as data instead of raising, so a stream can keep running while
the desktop is locked or in transition.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _empty(**extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": False,
        "status": "unavailable",
        "hwnd": None,
        "title": "",
        "process": "",
        "process_path": "",
        "pid": None,
    }
    result.update(extra)
    return result


def foreground_window_info() -> dict[str, Any]:
    """Return the current foreground window's title and process (no input)."""
    if sys.platform != "win32":
        return _empty(status="unsupported", error="foreground window is only available on Windows")

    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return _empty(status="no_window")
        length = _user32.GetWindowTextLengthW(hwnd)
        buffer = ctypes.create_unicode_buffer(length + 2)
        if length > 0:
            _user32.GetWindowTextW(hwnd, buffer, len(buffer))
        title = buffer.value.strip()
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return _empty(status="ok", hwnd=int(hwnd), title=title)

        process_path = ""
        process_name = ""
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if handle:
            try:
                path_buffer = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(len(path_buffer))
                if _kernel32.QueryFullProcessImageNameW(handle, 0, path_buffer, ctypes.byref(size)):
                    process_path = path_buffer.value
                    process_name = Path(process_path).name
            finally:
                _kernel32.CloseHandle(handle)

        return {
            "ok": True,
            "status": "ok",
            "hwnd": int(hwnd),
            "title": title,
            "process": process_name,
            "process_path": process_path,
            "pid": int(pid.value),
        }
    except Exception as exc:  # noqa: BLE001 - best-effort context lookup
        return _empty(status="error", error=f"{type(exc).__name__}: {exc}")
