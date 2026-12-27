"""Standalone virtual-screen preview window & AI mouse mount/release controller."""

from __future__ import annotations

import threading
from typing import Any


class VirtualScreenViewer:
    """Manages a standalone preview/interaction window for the background virtual screen."""

    def __init__(self, input_adapter: Any = None) -> None:
        self._input = input_adapter
        self._lock = threading.RLock()
        self._open = False
        self._fullscreen = False
        self._ai_mounted = False
        self._mount_reason = ""

    def open(self, *, fullscreen: bool = False) -> dict[str, Any]:
        with self._lock:
            self._open = True
            self._fullscreen = bool(fullscreen)
            return {
                "ok": True,
                "status": "ok",
                "open": self._open,
                "fullscreen": self._fullscreen,
            }

    def close(self) -> dict[str, Any]:
        with self._lock:
            self._open = False
            self._fullscreen = False
            if self._ai_mounted:
                self.unmount_ai_mouse()
            return {"ok": True, "status": "ok", "open": False}

    def toggle_fullscreen(self) -> dict[str, Any]:
        with self._lock:
            self._fullscreen = not self._fullscreen
            return {"ok": True, "status": "ok", "fullscreen": self._fullscreen}

    def mount_ai_mouse(self, reason: str = "", *, auto_approve: bool = False) -> dict[str, Any]:
        """Request mouse control when AI mounts onto the virtual screen."""
        with self._lock:
            self._mount_reason = reason
            if self._input is not None:
                res = self._input.request_ai_control(reason=reason, auto_approve=auto_approve)
                self._ai_mounted = bool(res.get("granted"))
                return {**res, "ai_mounted": self._ai_mounted}
            self._ai_mounted = bool(auto_approve)
            return {
                "ok": True,
                "status": "granted" if self._ai_mounted else "pending_user_approval",
                "ai_mounted": self._ai_mounted,
                "reason": reason,
            }

    def unmount_ai_mouse(self) -> dict[str, Any]:
        """Return mouse control back to the user when AI finishes."""
        with self._lock:
            self._ai_mounted = False
            self._mount_reason = ""
            if self._input is not None:
                res = self._input.release_ai_control()
                return {**res, "ai_mounted": False}
            return {"ok": True, "status": "ok", "ai_mounted": False}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "status": "ok",
                "open": self._open,
                "fullscreen": self._fullscreen,
                "ai_mounted": self._ai_mounted,
                "reason": self._mount_reason,
            }
