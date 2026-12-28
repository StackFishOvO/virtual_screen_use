"""Windows display & screenshot adapter using Win32 User32 / GDI32 + stdlib PNG encoder.

The adapter can target an independent Windows virtual monitor when a signed
IddCx driver such as the open-source Virtual Display Driver (MttVDD) is
installed and its control pipe is available.  The virtual monitor is always a
secondary mirror-mode display: it is placed to the right of the physical
desktop and the physical primary display stays at (0, 0).  The virtual display
must never become the Windows primary display.

When no such driver is present, the adapter truthfully falls back to the real
primary display ("primary_fallback") and says so in every response.
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from pathlib import Path
import struct
import sys
import threading
import time
from typing import Any
import zlib

from . import displayconfig_win
from .vdd_win import VddPipeClient

SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_CMONITORS = 80
SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
BI_RGB = 0
MONITORINFOF_PRIMARY = 0x00000001
DISPLAY_DEVICE_ACTIVE = 0x00000001

DISP_CHANGE_SUCCESSFUL = 0
CDS_TEST = 0x00000002
DM_BITSPERPEL = 0x00040000
DM_PELSWIDTH = 0x00080000
DM_PELSHEIGHT = 0x00100000
DM_DISPLAYFREQUENCY = 0x00400000
ENUM_CURRENT_SETTINGS = 0xFFFFFFFF
VIRTUAL_DISPLAY_MODES = ("mirror", "virtual_display")

_VIRTUAL_KEYWORDS = (
    "virtual display",
    "virtual monitor",
    "virtual driver",
    "mttvdd",
    "iddsample",
    "spacedesk",
    "luminoncore",
    "parsec vdd",
    "parsec virtual",
    "indirect display",
)


def _looks_virtual(text: str) -> bool:
    lowered = str(text).lower()
    return any(keyword in lowered for keyword in _VIRTUAL_KEYWORDS)


class _POINTL(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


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


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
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


class _DEVMODEW(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * 32),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("dmPosition", _POINTL),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * 32),
        ("dmLogPixels", wintypes.WORD),
        ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD),
        ("dmPelsHeight", wintypes.DWORD),
        ("dmDisplayFlags", wintypes.DWORD),
        ("dmDisplayFrequency", wintypes.DWORD),
        ("dmICMMethod", wintypes.DWORD),
        ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD),
        ("dmDitherType", wintypes.DWORD),
        ("dmReserved1", wintypes.DWORD),
        ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD),
        ("dmPanningHeight", wintypes.DWORD),
    ]


def _is_real_dll(obj: Any) -> bool:
    try:
        return isinstance(obj, ctypes.CDLL)
    except Exception:
        return False


def _clone_devmode(source: _DEVMODEW) -> _DEVMODEW:
    target = _DEVMODEW()
    ctypes.memmove(ctypes.addressof(target), ctypes.addressof(source), ctypes.sizeof(_DEVMODEW))
    return target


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

    def __init__(self, user32: Any = None, gdi32: Any = None, vdd_pipe: Any = None) -> None:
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

        # Do not auto-probe the pipe when a fake User32 is injected by tests.
        self._vdd_pipe = vdd_pipe
        if self._vdd_pipe is None and self._real_user32 and sys.platform == "win32":
            self._vdd_pipe = VddPipeClient()

        self._lock = threading.RLock()
        self._display_id = 1
        self._target_device: str | None = None
        self._width = 1920
        self._height = 1080
        self._refresh = 60
        self._ready = False
        self._is_primary = False
        self._is_virtual = False
        self._buffer_frames = 30
        self._mode = "primary_fallback"
        self._vdd_created = False
        self._saved_topology: list[dict[str, Any]] | None = None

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
            u.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFOEXW)]
            u.GetMonitorInfoW.restype = wintypes.BOOL
            u.EnumDisplayDevicesW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(_DISPLAY_DEVICEW), wintypes.DWORD,
            ]
            u.EnumDisplayDevicesW.restype = wintypes.BOOL
            u.EnumDisplaySettingsW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(_DEVMODEW),
            ]
            u.EnumDisplaySettingsW.restype = wintypes.BOOL
            u.ChangeDisplaySettingsExW.argtypes = [
                wintypes.LPCWSTR,
                ctypes.POINTER(_DEVMODEW),
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.c_void_p,
            ]
            u.ChangeDisplaySettingsExW.restype = wintypes.LONG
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

    def _display_devices(self) -> list[dict[str, Any]]:
        if not self._real_user32:
            return []
        devices: list[dict[str, Any]] = []
        try:
            for idx in range(32):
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

    def _monitors(self) -> list[dict[str, Any]]:
        if not self._real_user32:
            w, h = self._screen_size()
            if w <= 0 or h <= 0:
                return []
            return [
                {
                    "id": 1,
                    "primary": True,
                    "x": 0,
                    "y": 0,
                    "width": w,
                    "height": h,
                    "resolution": f"{w}x{h}",
                    "device": r"\\.\DISPLAY1",
                    "description": "primary",
                    "device_id": "",
                    "is_virtual": False,
                }
            ]
        monitors: list[dict[str, Any]] = []

        def _callback(hmon: Any, hdc: Any, rect_ptr: Any, lparam: Any) -> int:
            try:
                info = _MONITORINFOEXW()
                info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
                if self._user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                    monitors.append(
                        {
                            "primary": bool(int(info.dwFlags) & MONITORINFOF_PRIMARY),
                            "x": int(info.rcMonitor.left),
                            "y": int(info.rcMonitor.top),
                            "width": int(info.rcMonitor.right - info.rcMonitor.left),
                            "height": int(info.rcMonitor.bottom - info.rcMonitor.top),
                            "device": str(info.szDevice),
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

        devices = self._display_devices()
        adapters = {str(d.get("name", "")).lower(): d for d in devices}
        for mon in monitors:
            device = mon.get("device", "")
            parts: list[str] = []
            adapter = adapters.get(device.lower())
            if adapter:
                parts.extend([str(adapter.get("description", "")), str(adapter.get("device_id", ""))])
            if device:
                try:
                    dd = _DISPLAY_DEVICEW()
                    dd.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
                    if self._user32.EnumDisplayDevicesW(device, 0, ctypes.byref(dd), 0):
                        parts.extend([dd.DeviceString, dd.DeviceID])
                except Exception:
                    pass
            identity = " ".join(part for part in parts if part)
            mon["description"] = identity or "unknown"
            mon["device_id"] = adapter.get("device_id", "") if adapter else ""
            mon["is_virtual"] = _looks_virtual(identity)

        for idx, mon in enumerate(monitors, start=1):
            mon["id"] = idx
            mon["resolution"] = f"{mon['width']}x{mon['height']}"
        if not monitors:
            w, h = self._screen_size()
            if w > 0 and h > 0:
                monitors = [
                    {
                        "id": 1,
                        "primary": True,
                        "x": 0,
                        "y": 0,
                        "width": w,
                        "height": h,
                        "resolution": f"{w}x{h}",
                        "device": r"\\.\DISPLAY1",
                        "description": "primary",
                        "device_id": "",
                        "is_virtual": False,
                    }
                ]
        return monitors

    def _find_virtual_monitor(self, monitors: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        for monitor in monitors if monitors is not None else self._monitors():
            if monitor.get("is_virtual"):
                return monitor
        return None

    def _monitor_by_device(self, device: str | None, monitors: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        if not device:
            return None
        for monitor in monitors if monitors is not None else self._monitors():
            if monitor.get("device") == device:
                return monitor
        return None

    def _target_monitor(self, monitors: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        current = monitors if monitors is not None else self._monitors()
        if self._target_device:
            return self._monitor_by_device(self._target_device, current)
        if self._mode in VIRTUAL_DISPLAY_MODES:
            return self._find_virtual_monitor(current)
        for monitor in current:
            if monitor.get("primary"):
                return monitor
        return current[0] if current else None

    def _clone_vdd_info(self) -> dict[str, Any] | None:
        """Detect the VDD driver's target when Windows is in full-mirror mode.

        In Windows "duplicate" / full-mirror mode the VDD target is present in
        DisplayConfig but does *not* show up as a separate GDI monitor, and the
        DXGI/GDI output is shared with the physical primary display.  Return
        the VDD target info (plus the active physical primary monitor) in that
        case; otherwise ``None``.
        """
        if not self._real_user32 or self._user32 is None:
            return None
        try:
            targets = displayconfig_win.query_display_targets(self._user32)
        except Exception:
            return None
        vdd_targets = [t for t in targets if t.get("is_vdd")]
        if not vdd_targets:
            return None
        monitors = self._monitors()
        if self._find_virtual_monitor(monitors) is not None:
            # Extended desktop: the VDD has its own GDI monitor and is handled
            # by the normal extended/mirror layout code, not clone mode.
            return None
        primary = next((m for m in monitors if m.get("primary")), None)
        if primary is None:
            physical = [m for m in monitors if not m.get("is_virtual")]
            primary = physical[0] if physical else None
        if primary is None:
            return None
        return {"vdd": vdd_targets[0], "primary": primary, "targets": targets}

    def _clone_result(
        self,
        clone: dict[str, Any],
        *,
        width: int,
        height: int,
        refresh: int,
        created: bool,
    ) -> dict[str, Any]:
        primary = clone["primary"]
        vdd = clone.get("vdd", {})
        width = int(vdd.get("source_width") or primary.get("width") or width)
        height = int(vdd.get("source_height") or primary.get("height") or height)
        refresh = int(vdd.get("refresh") or refresh)
        self._target_device = str(primary.get("device") or "")
        self._display_id = int(primary.get("id", 1))
        self._width = width
        self._height = height
        self._refresh = refresh
        self._ready = True
        self._is_primary = False
        self._is_virtual = True
        self._vdd_created = bool(created)
        self._mode = "mirror"
        self._saved_topology = None
        return {
            "ok": True,
            "status": "ok",
            "mode": "mirror",
            "is_virtual": True,
            "display_id": self._display_id,
            "resolution": f"{width}x{height}",
            "width": width,
            "height": height,
            "requested_width": width,
            "requested_height": height,
            "refresh": refresh,
            "is_primary": False,
            "device": self._target_device,
            "vdd_pipe_available": self._vdd_pipe_available(),
            "vdd_created": bool(created),
            "clone_mode": True,
            "vdd_target_name": vdd.get("friendly_name", "VDD"),
            "note": (
                "Windows full-mirror (duplicate) mode detected: VDD shares the "
                "physical primary display's source; DXGI/GDI captures the shared output; "
                "virtual display is not primary"
            ),
        }

    # ------------------------------------------------------------------
    # Display mode / topology helpers
    # ------------------------------------------------------------------
    def _read_mode(self, device: str) -> _DEVMODEW | None:
        if not self._real_user32 or not device:
            return None
        try:
            dm = _DEVMODEW()
            dm.dmSize = ctypes.sizeof(_DEVMODEW)
            if not self._user32.EnumDisplaySettingsW(device, ENUM_CURRENT_SETTINGS, ctypes.byref(dm)):
                return None
            return dm
        except Exception:
            return None

    def _snapshot_topology(self, monitors: list[dict[str, Any]]) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for monitor in monitors:
            device = monitor.get("device")
            if not device:
                continue
            mode = self._read_mode(str(device))
            entries.append(
                {
                    "device": str(device),
                    "description": monitor.get("description", ""),
                    "x": int(monitor.get("x", 0)),
                    "y": int(monitor.get("y", 0)),
                    "width": int(mode.dmPelsWidth) if mode and mode.dmPelsWidth else int(monitor.get("width", 0)),
                    "height": int(mode.dmPelsHeight) if mode and mode.dmPelsHeight else int(monitor.get("height", 0)),
                    "refresh": int(mode.dmDisplayFrequency) if mode and mode.dmDisplayFrequency else 0,
                    "primary": bool(monitor.get("primary", False)),
                }
            )
        return entries

    def _apply_topology(self, entries: list[dict[str, Any]]) -> tuple[bool, str | None, list[str]]:
        """Apply a multi-monitor layout via QueryDisplayConfig/SetDisplayConfig.

        Each entry is ``{device, x, y, width?, height?, primary?}``.  Display
        modes are read from the active DisplayConfig paths and only source-mode
        positions are changed; the supplied layout is validated and applied in
        one SetDisplayConfig call.  The display placed at (0, 0) becomes the
        Windows primary display.  Returns ``(ok, error, notes)``.
        """
        if not entries:
            return True, None, []
        if not self._real_user32:
            return True, None, []
        try:
            monitors = self._monitors()
            return displayconfig_win.apply_positions(self._user32, monitors, entries)
        except Exception as exc:
            return False, f"display topology error: {exc}", []

    @staticmethod
    def _layout_mirror_secondary(monitors: list[dict[str, Any]], target: dict[str, Any], target_width: int | None = None) -> list[dict[str, Any]]:
        """Lay out physical monitors as the primary desktop and put the virtual target after them.

        Mirror-mode invariants:
        * the virtual target is NEVER the Windows primary display;
        * the physical primary monitor stays at (0, 0);
        * every physical monitor keeps its relative position (the whole desktop
          is re-anchored only if an earlier broken run left the VDD at (0, 0));
        * the virtual target is attached to the right of the physical desktop,
          with no position overlap.
        """
        target_device = target.get("device")
        if not target_device:
            return []
        physical = sorted(
            (
                m
                for m in monitors
                if m.get("device")
                and m.get("device") != target_device
                and not m.get("is_virtual")
            ),
            key=lambda m: (
                int(m.get("x", 0)),
                int(m.get("y", 0)),
                str(m.get("device", "")),
            ),
        )
        if not physical:
            return []
        primary = next((m for m in physical if m.get("primary")), None)
        if primary is None:
            # A previous build could leave only the VDD at (0, 0).  Pick the
            # leftmost physical monitor as the new primary before re-anchoring.
            primary = min(
                physical,
                key=lambda m: (
                    int(m.get("x", 0)),
                    int(m.get("y", 0)),
                    str(m.get("device", "")),
                ),
            )
        offset_x = -int(primary.get("x", 0) or 0)
        offset_y = -int(primary.get("y", 0) or 0)
        entries: list[dict[str, Any]] = []
        max_right = 0
        for monitor in physical:
            x = int(monitor.get("x", 0) or 0) + offset_x
            y = int(monitor.get("y", 0) or 0) + offset_y
            width = int(monitor.get("width", 0) or 0)
            height = int(monitor.get("height", 0) or 0)
            entries.append(
                {
                    "device": monitor["device"],
                    "x": x,
                    "y": y,
                    "width": width or None,
                    "height": height or None,
                    "refresh": None,
                    "primary": monitor is primary,
                }
            )
            max_right = max(max_right, x + width)
        target_x = max_right if max_right > 0 else int(primary.get("width", 0) or 0)
        entries.append(
            {
                "device": target_device,
                "x": target_x,
                "y": 0,
                "width": int(target_width or target.get("width", 0) or 0) or None,
                "height": int(target.get("height", 0) or 0) or None,
                "refresh": None,
                "primary": False,
            }
        )
        return entries

    def _requested_mode_supported(self, device: str, width: int, height: int, refresh: int) -> bool:
        """Return whether the target display accepts the requested mode."""
        if not self._real_user32:
            return True
        current = self._read_mode(device)
        if current is None:
            return False
        test = _clone_devmode(current)
        test.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_BITSPERPEL
        test.dmPelsWidth = int(width)
        test.dmPelsHeight = int(height)
        test.dmBitsPerPel = 32
        if refresh:
            test.dmFields |= DM_DISPLAYFREQUENCY
            test.dmDisplayFrequency = int(refresh)
        try:
            rc = int(
                self._user32.ChangeDisplaySettingsExW(
                    device, ctypes.byref(test), None, CDS_TEST, None
                )
            )
        except Exception:
            return False
        return rc == DISP_CHANGE_SUCCESSFUL

    def _apply_saved_topology(self) -> tuple[bool, str | None, list[str]]:
        if not self._saved_topology:
            return True, None, []
        current = self._monitors()
        current_by_device = {str(m.get("device")): m for m in current if m.get("device")}
        entries: list[dict[str, Any]] = []
        max_right = 0
        restored_devices: set[str] = set()
        for saved in self._saved_topology:
            device = str(saved.get("device") or "")
            if not device or device not in current_by_device:
                continue
            entries.append(
                {
                    "device": device,
                    "x": int(saved.get("x", 0)),
                    "y": int(saved.get("y", 0)),
                    "width": int(saved.get("width") or 0) or None,
                    "height": int(saved.get("height") or 0) or None,
                    "refresh": int(saved.get("refresh") or 0) or None,
                    "primary": bool(saved.get("primary", False)),
                }
            )
            restored_devices.add(device)
            max_right = max(max_right, int(saved.get("x", 0)) + int(saved.get("width", 0)))
        # Keep displays that did not exist in the saved baseline (normally the
        # virtual monitor we added) attached to the right instead of leaving
        # them at (0, 0) and stealing the primary position.
        for monitor in current:
            device = str(monitor.get("device") or "")
            if not device or device in restored_devices:
                continue
            x = max_right + 16 if max_right else 0
            entries.append(
                {
                    "device": device,
                    "x": x,
                    "y": 0,
                    "width": None,
                    "height": None,
                    "refresh": None,
                    "primary": False,
                }
            )
            max_right = x + int(monitor.get("width", 0))
        return self._apply_topology(entries)

    def _vdd_pipe_available(self) -> bool:
        if self._vdd_pipe is None:
            return False
        try:
            if hasattr(self._vdd_pipe, "available"):
                return bool(self._vdd_pipe.available())
            return True
        except Exception:
            return False

    def _vdd_set_display_count(self, count: int) -> tuple[bool, str | None]:
        if self._vdd_pipe is None:
            return False, "VDD pipe unavailable"
        try:
            if hasattr(self._vdd_pipe, "set_display_count"):
                return self._vdd_pipe.set_display_count(count)
            if hasattr(self._vdd_pipe, "send"):
                return self._vdd_pipe.send(f"SETDISPLAYCOUNT {int(count)}")
            return False, "VDD pipe client has no send method"
        except Exception as exc:
            return False, str(exc)

    def _wait_for_virtual_monitor(self, timeout: float = 8.0) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            monitors = self._monitors()
            target = self._find_virtual_monitor(monitors)
            if target is not None:
                return target
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.25)

    def _fallback_create(
        self,
        width: int,
        height: int,
        refresh: int,
        note: str,
        *,
        pipe_available: bool,
        error: str | None = None,
    ) -> dict[str, Any]:
        actual_w, actual_h = self._screen_size()
        if actual_w <= 0 or actual_h <= 0:
            return {"ok": False, "status": "error", "error": "cannot read primary display size"}
        self._target_device = None
        self._width = actual_w
        self._height = actual_h
        self._refresh = int(refresh)
        self._ready = True
        self._is_primary = True
        self._is_virtual = False
        self._mode = "primary_fallback"
        self._display_id = 1
        self._vdd_created = False
        self._saved_topology = None
        result: dict[str, Any] = {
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
            "vdd_pipe_available": bool(pipe_available),
            "note": note,
        }
        if error:
            result["vdd_error"] = error
        return result

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def create(self, width: int = 1920, height: int = 1080, refresh: int = 60) -> dict[str, Any]:
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32 unavailable"}
        with self._lock:
            if self._ready:
                target = self._target_monitor()
                actual_w = int(target["width"]) if target else self._width
                actual_h = int(target["height"]) if target else self._height
                return {
                    "ok": True,
                    "status": "ok",
                    "mode": self._mode,
                    "is_virtual": bool(self._is_virtual),
                    "display_id": self._display_id,
                    "resolution": f"{actual_w}x{actual_h}",
                    "width": actual_w,
                    "height": actual_h,
                    "is_primary": bool(self._is_primary),
                    "note": "display target already exists",
                }

            pipe_available = self._vdd_pipe_available()
            monitors = self._monitors()
            target = self._find_virtual_monitor(monitors)
            created = False
            pre_monitors = monitors
            if target is None:
                clone = self._clone_vdd_info()
                if clone is not None:
                    return self._clone_result(
                        clone, width=width, height=height, refresh=refresh, created=False
                    )
            if target is None and pipe_available:
                pre_monitors = monitors
                sent, send_error = self._vdd_set_display_count(1)
                if sent:
                    deadline = time.monotonic() + 8.0
                    clone = None
                    while True:
                        monitors = self._monitors()
                        target = self._find_virtual_monitor(monitors)
                        if target is not None:
                            break
                        clone = self._clone_vdd_info()
                        if clone is not None:
                            break
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.25)
                    if target is None and clone is None:
                        self._vdd_set_display_count(0)
                        return self._fallback_create(
                            width,
                            height,
                            refresh,
                            "VDD pipe accepted SETDISPLAYCOUNT 1 but no virtual monitor appeared; "
                            "using the real primary display",
                            pipe_available=pipe_available,
                            error=send_error or "virtual monitor did not appear within 8s",
                        )
                    created = True
                    if target is None and clone is not None:
                        return self._clone_result(
                            clone, width=width, height=height, refresh=refresh, created=True
                        )
                    monitors = self._monitors()
                else:
                    pipe_available = False
                    # Remember why the pipe probe/command failed; the fallback note stays honest.
                    self._vdd_pipe_available_error = send_error  # type: ignore[attr-defined]

            if target is None:
                note = (
                    "No active virtual display was detected; using the real primary display as the "
                    "control/screenshot target. Install a signed IddCx virtual display driver "
                    "(for example the open-source Virtual Display Driver / MttVDD) to enable an "
                    "independent virtual monitor."
                )
                if pipe_available:
                    note = (
                        "VDD control pipe is available but no virtual monitor was detected; "
                        "using the real primary display. Check the VDD XML configuration and device state."
                    )
                return self._fallback_create(
                    width,
                    height,
                    refresh,
                    note,
                    pipe_available=pipe_available,
                    error=getattr(self, "_vdd_pipe_available_error", None),
                )

            target_device = str(target.get("device") or "")
            if not target_device:
                return self._fallback_create(
                    width,
                    height,
                    refresh,
                    "Detected virtual monitor has no device name; using the real primary display",
                    pipe_available=pipe_available,
                )

            self._vdd_created = created
            target_width = int(width)
            target_height = int(height)
            target_refresh = int(refresh)
            mode_note: str | None = None
            if not self._requested_mode_supported(
                target_device, target_width, target_height, target_refresh
            ):
                current_mode = self._read_mode(target_device)
                if current_mode is not None and current_mode.dmPelsWidth and current_mode.dmPelsHeight:
                    fallback_width = int(current_mode.dmPelsWidth)
                    fallback_height = int(current_mode.dmPelsHeight)
                    fallback_refresh = int(current_mode.dmDisplayFrequency or 0)
                else:
                    fallback_width = int(target.get("width", 0) or 0)
                    fallback_height = int(target.get("height", 0) or 0)
                    fallback_refresh = 0
                if fallback_width <= 0 or fallback_height <= 0:
                    fallback_width, fallback_height = int(width), int(height)
                mode_note = (
                    f"requested {width}x{height}@{refresh or 'current'} not supported by "
                    f"virtual display; keeping {fallback_width}x{fallback_height}"
                    f"@{fallback_refresh or 'current'}"
                )
                target_width = fallback_width
                target_height = fallback_height
                target_refresh = fallback_refresh
            layout = self._layout_mirror_secondary(monitors, target, target_width=target_width)
            if layout:
                # The target entry created by the helper has no refresh; fill in
                # the requested mode so the source position and target mode are
                # applied in one SetDisplayConfig call.
                for entry in layout:
                    if entry.get("device") == target_device:
                        entry["height"] = target_height
                        entry["refresh"] = target_refresh
                        entry["width"] = target_width
                # The baseline is the physical-only mirror layout.  The virtual
                # display is never part of the baseline: destroy() will always
                # unplug it, even when it already existed before this adapter
                # started.
                physical_baseline: list[dict[str, Any]] = []
                for entry in layout:
                    device = str(entry.get("device") or "")
                    if not device or device == target_device:
                        continue
                    current = self._monitor_by_device(device, monitors)
                    if current is None:
                        continue
                    physical_baseline.append(
                        {
                            "device": device,
                            "description": current.get("description", ""),
                            "x": int(entry.get("x", 0)),
                            "y": int(entry.get("y", 0)),
                            "width": int(current.get("width", 0) or entry.get("width") or 0),
                            "height": int(current.get("height", 0) or entry.get("height") or 0),
                            "refresh": 0,
                            "primary": bool(entry.get("primary", False)),
                        }
                    )
                self._saved_topology = physical_baseline
                ok, apply_error, mode_notes = self._apply_topology(layout)
                if mode_note:
                    mode_notes = [mode_note, *mode_notes]
            else:
                ok, apply_error, mode_notes = False, "virtual display has no usable device name", []

            if not ok:
                rollback_ok, rollback_error, _ = self._apply_saved_topology()
                if created:
                    self._vdd_set_display_count(0)
                self._saved_topology = None
                self._vdd_created = False
                if rollback_ok:
                    return self._fallback_create(
                        width,
                        height,
                        refresh,
                        "Could not activate the virtual display layout; restored the baseline and using "
                        "the real primary display",
                        pipe_available=pipe_available,
                        error=f"{apply_error}; rollback: {rollback_error or 'ok'}",
                    )
                return {
                    "ok": False,
                    "status": "error",
                    "error": f"failed to activate virtual display: {apply_error}; "
                             f"baseline restore failed: {rollback_error}",
                    "mode": "mirror",
                    "is_virtual": False,
                }

            fresh_monitors = self._monitors()
            fresh_target = self._monitor_by_device(target_device, fresh_monitors)
            if fresh_target is None:
                rollback_ok, rollback_error, _ = self._apply_saved_topology()
                if created:
                    self._vdd_set_display_count(0)
                self._saved_topology = None
                self._vdd_created = False
                if rollback_ok:
                    return self._fallback_create(
                        width,
                        height,
                        refresh,
                        "Virtual display disappeared after applying the layout; using the real primary display",
                        pipe_available=pipe_available,
                        error=rollback_error,
                    )
                return {
                    "ok": False,
                    "status": "error",
                    "error": "virtual display disappeared after applying layout and baseline restore failed",
                    "mode": "mirror",
                    "is_virtual": False,
                }

            if fresh_target.get("primary", False) or not any(
                m.get("primary", False) and not m.get("is_virtual") for m in fresh_monitors
            ):
                rollback_ok, rollback_error, _ = self._apply_saved_topology()
                if created:
                    self._vdd_set_display_count(0)
                self._saved_topology = None
                self._vdd_created = False
                return {
                    "ok": False,
                    "status": "error",
                    "error": (
                        "virtual display must never be the primary display; "
                        f"rollback {'ok' if rollback_ok else 'failed: ' + str(rollback_error)}"
                    ),
                    "mode": "mirror",
                    "is_virtual": False,
                }

            mode = self._read_mode(target_device)
            self._target_device = target_device
            self._display_id = int(fresh_target.get("id", self._display_id))
            self._width = int(fresh_target.get("width", width))
            self._height = int(fresh_target.get("height", height))
            self._refresh = int(mode.dmDisplayFrequency) if mode and mode.dmDisplayFrequency else int(refresh)
            self._ready = True
            self._is_primary = False
            self._is_virtual = True
            self._mode = "mirror"
            note_parts = ["mirror mode: virtual display active as secondary display"]
            if mode_notes:
                note_parts.append("; ".join(mode_notes))
            physical_primary = next(
                (m for m in fresh_monitors if m.get("primary") and not m.get("is_virtual")),
                None,
            )
            if physical_primary is not None:
                note_parts.append(f"physical primary remains at (0, 0): {physical_primary.get('device')}")
            return {
                "ok": True,
                "status": "ok",
                "mode": self._mode,
                "is_virtual": True,
                "display_id": self._display_id,
                "resolution": f"{self._width}x{self._height}",
                "width": self._width,
                "height": self._height,
                "requested_width": int(width),
                "requested_height": int(height),
                "refresh": self._refresh,
                "is_primary": bool(self._is_primary),
                "device": target_device,
                "vdd_pipe_available": bool(pipe_available),
                "vdd_created": bool(created),
                "note": "; ".join(note_parts),
            }

    def set_primary(self, display_id: int | str | None = None) -> dict[str, Any]:
        with self._lock:
            if not self._ready:
                return {"ok": False, "status": "error", "error": "display target is not created; call display.create first"}

            if display_id is not None:
                try:
                    requested = int(display_id)
                except (TypeError, ValueError):
                    requested = -1
                if requested != self._display_id:
                    return {
                        "ok": False,
                        "status": "error",
                        "error": f"display_id {display_id!r} is not the active control display (id={self._display_id})",
                    }

            if self._mode in VIRTUAL_DISPLAY_MODES:
                return {
                    "ok": False,
                    "status": "forbidden",
                    "error": (
                        "display.set_primary is disabled in mirror mode: "
                        "the virtual display must never be the Windows primary display"
                    ),
                    "is_primary": False,
                    "mode": self._mode,
                }

            self._is_primary = True
            return {
                "ok": True,
                "status": "ok",
                "display_id": self._display_id,
                "is_primary": True,
                "mode": self._mode,
                "resolution": f"{self._width}x{self._height}",
            }

    def restore_primary(self) -> dict[str, Any]:
        with self._lock:
            if self._mode not in VIRTUAL_DISPLAY_MODES or not self._saved_topology:
                return {
                    "ok": True,
                    "status": "ok",
                    "is_primary": False,
                    "baseline_restored": True,
                    "mode": self._mode,
                    "note": "primary fallback: no display topology was changed",
                }
            ok, error, mode_notes = self._apply_saved_topology()
            if not ok:
                return {
                    "ok": False,
                    "status": "error",
                    "is_primary": self._is_primary,
                    "baseline_restored": False,
                    "error": error,
                }
            self._is_primary = False
            fresh = self._target_monitor(self._monitors())
            if fresh:
                self._display_id = int(fresh.get("id", self._display_id))
            return {
                "ok": True,
                "status": "ok",
                "is_primary": False,
                "baseline_restored": True,
                "mode": self._mode,
                "resolution": f"{self._width}x{self._height}",
                "note": "; ".join(mode_notes) if mode_notes else "baseline display topology restored",
            }

    def destroy(self) -> dict[str, Any]:
        with self._lock:
            old_mode = self._mode
            if not self._ready:
                return {
                    "ok": True,
                    "status": "not_running",
                    "released": False,
                    "baseline_restored": True,
                    "mode": old_mode,
                }
            if old_mode not in VIRTUAL_DISPLAY_MODES:
                self._ready = False
                self._is_primary = False
                self._is_virtual = False
                self._target_device = None
                self._saved_topology = None
                self._vdd_created = False
                self._mode = "primary_fallback"
                return {
                    "ok": True,
                    "status": "ok",
                    "released": False,
                    "baseline_restored": True,
                    "mode": old_mode,
                }

            restore = self.restore_primary()
            count_ok = True
            count_error: str | None = None
            removed = False
            was_vdd_created = bool(self._vdd_created)
            # Mirror-mode teardown always unplugs the virtual monitor, even if
            # it already existed before this adapter process started.  A
            # pre-existing VDD otherwise cannot be hidden/unplugged and would
            # keep an unmirrored display alive.
            count_ok, count_error = self._vdd_set_display_count(0)
            removed = bool(count_ok)
            self._ready = False
            self._is_primary = False
            self._is_virtual = False
            self._target_device = None
            self._saved_topology = None
            self._vdd_created = False
            self._mode = "primary_fallback"
            ok = bool(restore.get("ok")) and bool(count_ok)
            note = "virtual monitor removed" if removed else "virtual monitor could not be removed"
            result: dict[str, Any] = {
                "ok": ok,
                "status": "ok" if ok else "error",
                "released": old_mode in VIRTUAL_DISPLAY_MODES,
                "baseline_restored": bool(restore.get("baseline_restored", False)),
                "vdd_removed": bool(removed),
                "vdd_display_count_reset": bool(count_ok),
                "mode": old_mode,
                "note": note,
            }
            if count_error:
                result["error"] = count_error
            return result

    def status(self) -> dict[str, Any]:
        with self._lock:
            monitors = self._monitors() if self._ready else []
            target = self._target_monitor(monitors) if self._ready else None
            clone: dict[str, Any] | None = None
            if self._ready and target is None and self._mode in VIRTUAL_DISPLAY_MODES:
                clone = self._clone_vdd_info()
                if clone is not None:
                    primary = clone["primary"]
                    self._target_device = str(primary.get("device") or "")
                    self._display_id = int(primary.get("id", self._display_id))
                    target = primary
                    self._is_virtual = True
            if target:
                w = int(target.get("width", self._width))
                h = int(target.get("height", self._height))
                resolution = str(target.get("resolution", f"{w}x{h}"))
            else:
                actual = self._screen_size()
                w, h = actual if actual[0] > 0 else (self._width, self._height)
                resolution = f"{w}x{h}"
            vdd_active = bool(
                self._ready and self._mode in VIRTUAL_DISPLAY_MODES and target is not None
            )
            ready = bool(
                self._ready
                and (self._mode not in VIRTUAL_DISPLAY_MODES or target is not None)
            )
            if target is not None:
                self._is_primary = bool(target.get("primary", False)) and (
                    self._mode not in VIRTUAL_DISPLAY_MODES
                )
            else:
                self._is_primary = False
            vdd_detected = bool(
                self._find_virtual_monitor(monitors) is not None or clone is not None
            )
            result = {
                "ok": True,
                "status": "ok",
                "ready": ready,
                "is_primary": bool(self._is_primary),
                "virtual_display_active": vdd_active,
                "virtual_display_id": int(target.get("id")) if vdd_active and target else None,
                "is_virtual": bool(self._is_virtual and target is not None),
                "mode": self._mode,
                "resolution": resolution,
                "width": w,
                "height": h,
                "display_id": self._display_id,
                "target_device": self._target_device,
                "active_displays": monitors,
                "buffer_frames": self._buffer_frames,
                "vdd_pipe_available": self._vdd_pipe_available(),
                "vdd_detected": vdd_detected,
                "vdd_created_by_adapter": bool(self._vdd_created),
            }
            if clone is not None:
                result["clone_mode"] = True
                result["vdd_target_name"] = clone.get("vdd", {}).get("friendly_name", "")
            return result

    def screenshot(
        self,
        out_path: str | Path | None = None,
        *,
        with_thumb: bool = False,
    ) -> dict[str, Any]:
        if self._user32 is None or self._gdi32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32/gdi32 unavailable"}

        source_x = 0
        source_y = 0
        target = None
        if self._ready and self._mode in VIRTUAL_DISPLAY_MODES:
            target = self._target_monitor()
            if target is None:
                return {
                    "ok": False,
                    "status": "error",
                    "error": "virtual display target is missing; cannot capture",
                }
            source_x = int(target.get("x", 0))
            source_y = int(target.get("y", 0))
            width = int(target.get("width", 0))
            height = int(target.get("height", 0))
        else:
            width, height = self._screen_size()
        if width <= 0 or height <= 0:
            return {"ok": False, "status": "error", "error": "invalid screen dimensions"}

        hdc_screen = self._user32.GetDC(None)
        hdc_mem = self._gdi32.CreateCompatibleDC(hdc_screen)
        hbmp = self._gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
        old_obj = self._gdi32.SelectObject(hdc_mem, hbmp)
        try:
            self._gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_screen, source_x, source_y, SRCCOPY)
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
            "is_virtual": bool(self._is_virtual and target is not None),
            "source_x": source_x,
            "source_y": source_y,
        }
        if target is not None:
            result["display_id"] = int(target.get("id", self._display_id))
            result["device"] = target.get("device")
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
            note = (
                "capture follows the active virtual display resolution"
                if self._mode in VIRTUAL_DISPLAY_MODES
                else "capture always uses the real primary display resolution"
            )
            return {
                "ok": True,
                "status": "ok",
                "buffer_frames": self._buffer_frames,
                "width": self._width,
                "height": self._height,
                "note": note,
            }

    def probe_iddcx(self) -> dict[str, Any]:
        """Probe whether a Windows IddCx indirect display adapter is installed/active."""
        if self._user32 is None:
            return {"ok": False, "status": "unsupported", "iddcx_present": False}
        devices = self._display_devices()
        monitors = self._monitors()
        keywords = (
            "iddcx",
            "indirect display",
            "virtual display",
            "virtual monitor",
            "virtual driver",
            "xddm",
            "umdf",
            "wudf",
            "spacedesk",
            "parsec",
            "luminoncore",
            "mttvdd",
        )
        iddcx_devices = [
            d
            for d in devices
            if any(k in (str(d.get("description", "")) + " " + str(d.get("device_id", ""))).lower() for k in keywords)
        ]
        virtual_monitors = [m for m in monitors if m.get("is_virtual")]
        present = bool(iddcx_devices or virtual_monitors)
        pipe_available = self._vdd_pipe_available()
        return {
            "ok": True,
            "status": "ok",
            "iddcx_present": present,
            "vdd_pipe_available": bool(pipe_available),
            "virtual_monitor_count": len(virtual_monitors),
            "monitor_count": len(monitors) if monitors else len([d for d in devices if d.get("active")]),
            "devices": devices,
            "iddcx_devices": iddcx_devices,
            "virtual_monitors": virtual_monitors,
            "note": (
                "IddCx/virtual display detected; display.create() will target the virtual monitor"
                if present
                else "No IddCx/virtual display adapter detected; primary_fallback mode is in use"
            ),
        }
