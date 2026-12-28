"""Minimal client for the Virtual Display Driver (MttVDD) named pipe.

The open-source Virtual Display Driver exposes one command pipe per process.
Commands are UTF-16LE encoded and deliberately have no framing; the driver
receives ``SETDISPLAYCOUNT <n>`` (or ``PING``) and acts on it.  This module only
sends the small set of commands needed to create/destroy the virtual monitor;
resolution and monitor placement are handled through normal Win32 display APIs.
"""

from __future__ import annotations

from typing import Any

VDD_PIPE_NAME = r"\\.\pipe\MTTVirtualDisplayPipe"
MAX_COMMAND_CHARS = 127


class VddPipeClient:
    """Send fire-and-forget commands to the VDD control pipe."""

    def __init__(self, pipe_name: str = VDD_PIPE_NAME) -> None:
        self.pipe_name = pipe_name
        self.last_error: str | None = None

    def _open(self) -> Any:
        last_exc: Exception | None = None
        try:
            return open(self.pipe_name, "rb+", buffering=0)
        except OSError as exc:
            last_exc = exc
        # Some pipe configurations only grant write access.
        try:
            return open(self.pipe_name, "wb", buffering=0)
        except OSError:
            raise last_exc if last_exc is not None else OSError("VDD pipe unavailable")

    def available(self) -> bool:
        try:
            with self._open():
                pass
            self.last_error = None
            return True
        except OSError as exc:
            self.last_error = str(exc)
            return False

    def send(self, command: str) -> tuple[bool, str | None]:
        text = str(command)
        if len(text) > MAX_COMMAND_CHARS:
            self.last_error = f"VDD command too long ({len(text)} > {MAX_COMMAND_CHARS})"
            return False, self.last_error
        try:
            payload = text.encode("utf-16-le")
            with self._open() as pipe:
                pipe.write(payload)
                try:
                    pipe.flush()
                except (AttributeError, OSError):
                    pass
            self.last_error = None
            return True, None
        except OSError as exc:
            self.last_error = str(exc)
            return False, self.last_error

    def set_display_count(self, count: int) -> tuple[bool, str | None]:
        count = max(0, min(99, int(count)))
        return self.send(f"SETDISPLAYCOUNT {count}")

    def ping(self) -> bool:
        ok, _ = self.send("PING")
        return ok


__all__ = ["VDD_PIPE_NAME", "VddPipeClient"]
