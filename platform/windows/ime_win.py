"""Windows IME state adapter."""

from __future__ import annotations

import threading
from typing import Any


class WindowsIMEAdapter:
    """Tracks and switches logical IME mode ('wubi' | 'english') on Windows."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._current = "english"

    def switch(self, target: str = "english") -> dict[str, Any]:
        norm = target.strip().lower()
        if norm not in ("wubi", "english"):
            return {"ok": False, "status": "error", "error": f"unsupported IME target: {target!r}"}
        with self._lock:
            self._current = norm
            return {"ok": True, "status": "ok", "current": self._current}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"ok": True, "status": "ok", "current": self._current}
