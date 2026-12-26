"""Windows display & screenshot adapter using Win32 User32 / GDI32 + stdlib PNG encoder."""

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
SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
BI_RGB = 0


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


class WindowsDisplayAdapter:
    """Win32 display management and GDI screen capture."""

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

        self._lock = threading.RLock()
        self._display_id = "win-display-1"
        self._width = 1920
        self._height = 1080
        self._refresh = 60
        self._ready = False
        self._is_primary = False

    def create(self, width: int = 1920, height: int = 1080, refresh: int = 60) -> dict[str, Any]:
        with self._lock:
            self._width = int(width)
            self._height = int(height)
            self._refresh = int(refresh)
            self._ready = True
            return {
                "ok": True,
                "status": "ok",
                "display_id": self._display_id,
                "resolution": f"{self._width}x{self._height}",
                "refresh": self._refresh,
            }

    def set_primary(self, display_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._is_primary = True
            return {
                "ok": True,
                "status": "ok",
                "display_id": display_id or self._display_id,
                "is_primary": True,
            }

    def destroy(self) -> dict[str, Any]:
        with self._lock:
            self._ready = False
            self._is_primary = False
            return {"ok": True, "status": "ok"}

    def status(self) -> dict[str, Any]:
        with self._lock:
            w, h = self._width, self._height
            if self._user32 is not None:
                try:
                    sw = int(self._user32.GetSystemMetrics(SM_CXSCREEN))
                    sh = int(self._user32.GetSystemMetrics(SM_CYSCREEN))
                    if sw > 0 and sh > 0:
                        w, h = sw, sh
                except Exception:
                    pass
            return {
                "ok": True,
                "status": "ok",
                "ready": self._ready or (self._user32 is not None),
                "is_primary": self._is_primary or (self._user32 is not None),
                "resolution": f"{w}x{h}",
                "display_id": self._display_id,
            }

    def screenshot(self, out_path: str | Path | None = None) -> dict[str, Any]:
        if self._user32 is None or self._gdi32 is None:
            return {"ok": False, "status": "unsupported", "error": "user32/gdi32 unavailable"}
        width = int(self._user32.GetSystemMetrics(SM_CXSCREEN))
        height = int(self._user32.GetSystemMetrics(SM_CYSCREEN))
        if width <= 0 or height <= 0:
            return {"ok": False, "status": "error", "error": "invalid screen dimensions"}

        hdc_screen = self._user32.GetDC(0)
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
        finally:
            self._gdi32.SelectObject(hdc_mem, old_obj)
            self._gdi32.DeleteObject(hbmp)
            self._gdi32.DeleteDC(hdc_mem)
            self._user32.ReleaseDC(0, hdc_screen)

        if out_path:
            p = Path(out_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(png_bytes)
            return {"ok": True, "status": "ok", "path": str(p), "width": width, "height": height}
        return {
            "ok": True,
            "status": "ok",
            "png_base64": base64.b64encode(png_bytes).decode("ascii"),
            "width": width,
            "height": height,
        }
