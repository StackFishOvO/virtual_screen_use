"""Platform-neutral contract for direct video-capture backends.

The core program only knows this small protocol.  Concrete implementations live
under the platform adapter packages (for example
``platform/windows/dxgi_capture.py``); unsupported platforms may return ``None``
from the bridge factory and the kernel falls back to the legacy screenshot
pipeline.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class VideoCaptureBackend(Protocol):
    """A platform adapter's direct video-capture backend."""

    def backend_name(self) -> str:
        """Stable backend identifier, e.g. ``dxgi_duplication``."""

    def available(self) -> dict[str, Any]:
        """Probe availability without starting a capture session."""

    def start(self, fps: int = 15) -> tuple[bool, str | None]:
        """Start capture at approximately *fps*."""

    def grab(self) -> dict[str, Any]:
        """Return one frame (or a ``no_frame`` result) as a plain mapping."""

    def stop(self) -> None:
        """Stop capture and release platform resources."""


__all__ = ["VideoCaptureBackend"]
