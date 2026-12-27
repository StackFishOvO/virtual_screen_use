"""Windows display & screenshot adapter using Win32 User32 / GDI32 + stdlib PNG encoder.

Windows cannot create a virtual monitor purely from user-space Python without an
IddCx kernel driver.  The adapter therefore uses the real primary display as the
control target ("primary_fallback" mode) and reports that fact explicitly in
every response instead of pretending a virtual screen exists.
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from pathlib import Path
import struct
import sys
import threading
from typing import Any
import zlib

SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_CMONITORS = 80
SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
BI_RGB = 0
MONITORINFOF_PRIMARY = 0x00000001
DISPLAY_DEVICE_ACTIVE = 0x00000001


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class _DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", wintypes.WCHAR * 32),
        ("DeviceString", wintypes.WCHAR * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", wintypes.WCHAR * 128),
        ("DeviceKey", wintypes.WCHAR * 128),
    ]


def _is_real_dll(obj: Any) -> bool:
    try:
        return isinstance(obj, ctypes.CDLL)
    except Exception:
        return False


def encode_png_rgba(width: int, height: int, bgra_bytes: bytes) -> bytes:
    """Encode raw top-down BGRA bytes into a valid PNG image using only stdlib."""
    raw_rows = bytearray()
    stride = width * 4
    for y in range(height):
        raw_rows.append(0)  # filter type 0 (None)
        row = bgra_bytes[y * stride : (y + 1) * stride]
        # Convert BGRA -> RGBA
        rgba = bytearray(stride)
        rgba[0::4] = row[2::4]
        rgba[1::4] = row[1::4]
        rgba[2::4] = row[0::4]
        rgba[3::4] = row[3::4]
        raw_rows.extend(rgba)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def encode_gray_thumb(width: int, height: int, bgra_bytes: bytes, thumb_w: int = 320, thumb_h: int = 180) -> bytes:
    """Down-sample a top-down BGRA frame to an 8-bit grayscale thumbnail."""
    out = bytearray(thumb_w * thumb_h)
    if width <= 0 or height <= 0 or len(bgra_bytes) < width * height * 4:
        return bytes(out)
    stride = width * 4
    for ty in range(thumb_h):
        sy = min(height - 1, int((ty + 0.5) * height / thumb_h))
        row_base = sy * stride
        for tx in range(thumb_w):
            sx = min(width - 1, int((tx + 0.5) * width / thumb_w))
            idx = row_base + sx * 4
            b = bgra_bytes[idx]
            g = bgra_bytes[idx + 1]
            r = bgra_bytes[idx + 2]
            out[ty * thumb_w + tx] = (114 * b + 587 * g + 299 * r) // 1000
    return bytes(out)


class WindowsDisplayAdapter:
    """Win32 display target management and GDI screen capture."""

    def __init__(self, user32: Any = None, gdi32: Any = None) -> None:
        if user32 is not None:
            self._user32 = user32
        elif sys.platform == "win32":
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        else:
            self._user32 = None

        if gdi32 is not None:
            self._gdi32 = gdi32
        elif sys.platform == "win32":
            self._gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        else:
            self._gdi32 = None

        self._real_user32 = _is_real_dll(self._user32)
        self._real_gdi32 = _is_real_dll(self._gdi32)
        if self._real_user32:
            self._setup_user32_prototypes()
        if self._real_gdi32:
            self._setup_gdi32_prototypes()
        if self._real_user32:
            self._enable_dpi_awareness()

        self._lock = threading.RLock()
        self._display_id = 1
        self._width = 1920
        self._height = 1080
        self._refresh = 60
        self._ready = False
        self._is_primary = False
        self._buffer_frames = 30
        self._mode = "primary_fallback"

    # ------------------------------------------------------------------
    # Prototypes / platform helpers
    # ------------------------------------------------------------------
    def _setup_user32_prototypes(self) -> None:
        u = self._user32
        try:
            u.GetSystemMetrics.argtypes = [ctypes.c_int]
            u.GetSystemMetrics.restype = ctypes.c_int
            u.SetProcessDPIAware.restype = wintypes.BOOL
            u.GetDC.argtypes = [ctypes.c_void_p]
            u.GetDC.restype = ctypes.c_void_p
            u.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            u.ReleaseDC.restype = ctypes.c_int
            u.EnumDisplayMonitors.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t,
            ]
            u.EnumDisplayMonitors.restype = wintypes.BOOL
            u.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
            u.GetMonitorInfoW.restype = wintypes.BOOL
            u.EnumDisplayDevicesW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(_DISPLAY_DEVICEW), wintypes.DWORD,
            ]
            u.EnumDisplayDevicesW.restype = wintypes.BOOL
        except Exception:
            pass

    def _setup_gdi32_prototypes(self) -> None:
        g = self._gdi32
        try:
            g.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
            g.CreateCompatibleDC.restype = ctypes.c_void_p
            g.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
            g.CreateCompatibleBitmap.restype = ctypes.c_void_p
            g.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            g.SelectObject.restype = ctypes.c_void_p
            g.BitBlt.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
            ]
            g.BitBlt.restype = wintypes.BOOL
            g.GetDIBits.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT, wintypes.UINT,
                ctypes.c_void_p, ctypes.POINTER(_BITMAPINFOHEADER), wintypes.UINT,
            ]
            g.GetDIBits.restype = ctypes.c_int
            g.DeleteObject.argtypes = [ctypes.c_void_p]
            g.DeleteObject.restype = wintypes.BOOL
            g.DeleteDC.argtypes = [ctypes.c_void_p]
            g.DeleteDC.restype = wintypes.BOOL
        except Exception:
            pass

    def _enable_dpi_awareness(self) -> None:
        try:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            fn = getattr(self._user32, "SetProcessDpiAwarenessContext", None)
            if fn is not None:
                fn.argtypes = [ctypes.c_void_p]
                fn.restype = wintypes.BOOL
                fn(ctypes.c_void_p(-4))
                return
        except Exception:
            pass
        try:
            self._user32.SetProcessDPIAware()
        except Exception:
            pass

    def _screen_size(self) -> tuple[int, int]:
        if self._user32 is None:
            return 0, 0
        try:
            w = int(self._user32.GetSystemMetrics(SM_CXSCREEN))
            h = int(self._user32.GetSystemMetrics(SM_CYSCREEN))
            return (w, h) if w > 0 and h > 0 else (0, 0)
        except Exception:
            return 0, 0

    def _monitors(self) -> list[dict[str, Any]]:
        if not self._real_user32:
            w, h = self._screen_size()
            return [{"id": 1, "primary": True, "x": 0, "y": 0, "width": w, "height": h}] if w > 0 else []
        monitors: list[dict[str, Any]] = []

        def _callback(hmon: Any, hdc: Any, rect_ptr: Any, lparam: Any) -> int:
            try:
                info = _MONITORINFO()
                info.cbSize = ctypes.sizeof(_MONITORINFO)
                if self._user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                    monitors.append(
                        {
                            "primary": bool(int(info.dwFlags) & MONITORINFOF_PRIMARY),
                            "x": int(info.rcMonitor.left),
                            "y": int(info.rcMonitor.top),
                            "width": int(info.rcMonitor.right - info.rcMonitor.left),
                            "height": int(info.rcMonitor.bottom - info.rcMonitor.top),
                        }
                    )
            except Exception:
                pass
            return 1

        callback = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t)(_callback)
        try:
            self._user32.EnumDisplayMonitors(None, None, ctypes.cast(callback, ctypes.c_void_p), 0)
        except Exception:
            pass
        for idx, mon in enumerate(monitors, start=1):
            mon["id"] = idx
            mon["resolution"] = f"{mon['width']}x{mon['height']}"
        if not monitors:
            w, h = self._screen_size()
            if w > 0:
                monitors = [{"id": 1, "primary": True, "x": 0, "y": 0, "width": w, "height": h, "resolution": f"{w}x{h}"}]
        return monitors

    def _display_devices(self) -> list[dict[str, Any]]:
        if not self._real_user32:
            return []
        devices: list[dict[str, Any]] = []
        try:
            for idx in range(16):
                dd = _DISPLAY_DEVICEW()
                dd.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
                if not self._user32.EnumDisplayDevicesW(None, idx, ctypes.byref(dd), 0):
                    break
                devices.append(
                    {
                        "name": dd.DeviceName,
                        "description": dd.DeviceString,
                        "device_id": dd.DeviceID,
                        "device_key": dd.DeviceKey,
                        "active": bool(int(dd.StateFlags) & DISPLAY_DEVICE_ACTIVE),
                        "state_flags": int(dd.StateFlags),
                    }
                )
        except Exception:
            pass
        return devices

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def create(self, width: int = 1920, height: int = 1080, refresh: int = 60) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        actual_w, actual_h = self._screen_size()
        if actual_w <= 0 or actual_h <= 0:
            return {"ok": False, "status": "error", "error": "cannot read primary display size"}
        with self._lock:
            self._width = actual_w
            self._height = actual_h
            self._refresh = int(refresh)
            self._ready = True
            self._is_primary = True
            return {
                "ok": True,
                "status": "ok",
                "mode": self._mode,
                "is_virtual": False,
                "display_id": self._display_id,
                "resolution": f"{actual_w}x{actual_h}",
                "width": actual_w,
                "height": actual_h,
                "requested_width": int(width),
                "requested_height": int(height),
                "refresh": self._refresh,
                "is_primary": True,
                "note": (
                    "Windows virtual monitor creation requires an IddCx driver; "
                    "using the real primary display as the control/screenshot target"
                ),
            }

    def set_primary(self, display_id: int | str | None = None) -> dict[str, Any]:
        with self._lock:
            if display_id is not None:
                try:
                    requested = int(display_id)
                except (TypeError, ValueError):
                    requested = -1
                if requested != self._display_id:
                    return {
                        "ok": False,
                        "status": "error",
                        "error": f"display_id {display_id!r} is not the primary fallback display (id={self._display_id})",
                    }
            if not self._ready:
                return {"ok": False, "status": "error", "error": "display target is not created; call display.create first"}
            self._is_primary = True
            return {
                "ok": True,
                "status": "ok",
                "display_id": self._display_id,
                "is_primary": True,
                "mode": self._mode,
                "resolution": f"{self._width}x{self._height}",
            }

    def destroy(self) -> dict[str, Any]:
        with self._lock:
            self._ready = False
            self._is_primary = False
            return {"ok": True, "status": "ok", "baseline_restored": True, "mode": self._mode}

    def status(self) -> dict[str, Any]:
        with self._lock:
            actual = self._screen_size()
            w, h = actual if actual[0] > 0 else (self._width, self._height)
            monitors = self._monitors() if self._ready else []
            return {
                "ok": True,
                "status": "ok",
                "ready": bool(self._ready),
                "is_primary": bool(self._is_primary),
                "virtual_display_active": bool(self._ready),
                "virtual_display_id": self._display_id if self._ready else None,
                "is_virtual": False,
                "mode": self._mode,
                "resolution": f"{w}x{h}",
                "width": w,
                "height": h,
                "display_id": self._display_id,
                "active_displays": monitors,
                "buffer_frames": self._buffer_frames,
            }

    def screenshot(
        self,
        out_path: str | Path | None = None,
        *,
        with_thumb: bool = False,
    ) -> dict[str, Any]:
        if self._user32 is None or self._gdi32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32/gdi32 unavailable"}
        width, height = self._screen_size()
        if width <= 0 or height <= 0:
            return {"ok": False, "status": "error", "error": "invalid screen dimensions"}

        hdc_screen = self._user32.GetDC(None)
        hdc_mem = self._gdi32.CreateCompatibleDC(hdc_screen)
        hbmp = self._gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
        old_obj = self._gdi32.SelectObject(hdc_mem, hbmp)
        try:
            self._gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_screen, 0, 0, SRCCOPY)
            bmi = _BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.biWidth = width
            bmi.biHeight = -height  # top-down DIB
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = BI_RGB
            buf = ctypes.create_string_buffer(width * height * 4)
            self._gdi32.GetDIBits(hdc_mem, hbmp, 0, height, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
            png_bytes = encode_png_rgba(width, height, buf.raw)
            thumb_bytes = encode_gray_thumb(width, height, buf.raw) if with_thumb else None
        finally:
            try:
                self._gdi32.SelectObject(hdc_mem, old_obj)
                self._gdi32.DeleteObject(hbmp)
                self._gdi32.DeleteDC(hdc_mem)
                self._user32.ReleaseDC(None, hdc_screen)
            except Exception:
                pass

        result: dict[str, Any] = {
            "ok": True,
            "status": "ok",
            "png_bytes": png_bytes,
            "width": width,
            "height": height,
            "display_id": self._display_id,
            "mode": self._mode,
            "is_virtual": False,
        }
        if with_thumb:
            result["thumb_bytes"] = thumb_bytes
            result["thumb_width"] = 320
            result["thumb_height"] = 180
        if out_path:
            p = Path(out_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(png_bytes)
            result["path"] = str(p)
        else:
            result["png_base64"] = base64.b64encode(png_bytes).decode("ascii")
        return result

    def set_buffer_config(self, *, frames: int | None = None, width: int | None = None, height: int | None = None) -> dict[str, Any]:
        """Dynamically adjust capture buffer frame count and target resolution metadata."""
        with self._lock:
            if frames is not None:
                self._buffer_frames = max(1, int(frames))
            if width is not None:
                self._width = max(160, int(width))
            if height is not None:
                self._height = max(120, int(height))
            return {
                "ok": True,
                "status": "ok",
                "buffer_frames": self._buffer_frames,
                "width": self._width,
                "height": self._height,
                "note": "capture always uses the real primary display resolution",
            }

    def probe_iddcx(self) -> dict[str, Any]:
        """Probe whether a Windows IddCx indirect display adapter is installed/active."""
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "iddcx_present": False}
        devices = self._display_devices()
        monitors = self._monitors()
        keywords = ("iddcx", "indirect display", "virtual display", "virtual monitor", "xddm", "umdf", "wudf", "spacedesk", "parsec", "luminoncore", "virtual monitor")
        iddcx_devices = [
            d
            for d in devices
            if any(k in (str(d.get("description", "")) + " " + str(d.get("device_id", ""))).lower() for k in keywords)
        ]
        present = bool(iddcx_devices)
        return {
            "ok": True,
            "status": "ok",
            "iddcx_present": present,
            "monitor_count": len(monitors) if monitors else len([d for d in devices if d.get("active")]),
            "devices": devices,
            "iddcx_devices": iddcx_devices,
            "note": (
                "IddCx/virtual display adapter detected; create() still uses the primary display target"
                if present
                else "No IddCx/virtual display adapter detected; primary_fallback mode is in use"
            ),
        }
