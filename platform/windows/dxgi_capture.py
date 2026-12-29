"""DXGI Desktop Duplication capture for the Windows video stream.

Frames come directly from the compositor output (no GDI BitBlt / screenshot
polling).  dxcam owns the DXGI duplication COM objects; this wrapper keeps a
small, stable API for the core stream and converts failures into data.
"""

from __future__ import annotations

import time
from typing import Any


class DxgiCapture:
    """Thin wrapper around one dxcam output."""

    def __init__(
        self,
        *,
        device_idx: int = 0,
        output_idx: int = 0,
        output_color: str = "RGB",
        backend: str = "dxgi",
        processor_backend: str = "numpy",
    ) -> None:
        self.device_idx = int(device_idx)
        self.output_idx = int(output_idx)
        self.output_color = output_color
        self.backend = backend
        self.processor_backend = processor_backend
        self._camera: Any = None
        self._running = False
        self._last_error: str | None = None

    def backend_name(self) -> str:
        return "dxgi_duplication"

    @staticmethod
    def available() -> dict[str, Any]:
        try:
            import dxcam  # type: ignore  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": "unavailable",
                "backend": "dxgi_duplication",
                "error": f"dxcam import failed: {type(exc).__name__}: {exc}",
            }
        return {"ok": True, "status": "available", "backend": "dxgi_duplication"}

    def start(self, fps: int = 15) -> tuple[bool, str | None]:
        if self._running:
            return True, None
        try:
            import dxcam  # type: ignore
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"dxcam import failed: {type(exc).__name__}: {exc}"
            return False, self._last_error
        try:
            camera = dxcam.create(
                device_idx=self.device_idx,
                output_idx=self.output_idx,
                output_color=self.output_color,
                backend=self.backend,
                processor_backend=self.processor_backend,
            )
            if camera is None:
                self._last_error = "dxcam returned no output device"
                return False, self._last_error
            camera.start(target_fps=max(1, int(fps)), video_mode=True)
            self._camera = camera
            self._running = True
            return True, None
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            return False, self._last_error

    def grab(self) -> dict[str, Any]:
        """Return one frame if the desktop changed, otherwise a no_frame result."""
        if not self._running or self._camera is None:
            return {"ok": False, "status": "not_started", "error": self._last_error or "capture is not running"}
        try:
            frame = self._camera.grab()
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            return {"ok": False, "status": "error", "error": self._last_error}
        if frame is None:
            return {"ok": True, "status": "no_frame", "image": None, "ts_ms": int(time.time() * 1000)}
        return {"ok": True, "status": "ok", "image": frame, "ts_ms": int(time.time() * 1000)}

    def stop(self) -> None:
        camera = self._camera
        self._camera = None
        self._running = False
        if camera is not None:
            try:
                camera.stop()
            except Exception:  # noqa: BLE001 - best effort during shutdown
                pass
            try:
                camera.release()
            except Exception:  # noqa: BLE001
                pass

    def status(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "available": self._last_error is None if self._running else None,
            "device_idx": self.device_idx,
            "output_idx": self.output_idx,
            "output_color": self.output_color,
            "backend": self.backend,
            "last_error": self._last_error,
        }
