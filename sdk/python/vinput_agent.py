"""Lightweight Python SDK wrapping the vinput-agent IPC protocol."""

from __future__ import annotations

import json
from pathlib import Path
import socket
import uuid
from typing import Any


class VInputError(RuntimeError):
    """Raised when the kernel IPC server returns ok=false."""


class Client:
    """Thin JSON Lines IPC client; contains no business logic."""

    def __init__(
        self,
        socket_path: str = "/tmp/vinput-agent.sock",
        token: str | None = None,
        token_dir: str = "/tmp/vinput-agent-tokens",
        role: str = "script",
        timeout: float = 30.0,
    ) -> None:
        self.socket_path = socket_path
        self.token = token or (Path(token_dir) / f"{role}.token").read_text(encoding="utf-8").strip()
        self.timeout = timeout

    @classmethod
    def connect(
        cls,
        socket_path: str = "/tmp/vinput-agent.sock",
        token_dir: str = "/tmp/vinput-agent-tokens",
        role: str = "script",
    ) -> "Client":
        return cls(socket_path=socket_path, token_dir=token_dir, role=role)

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        from core.ipc_server import send_ipc_request

        resp = send_ipc_request(
            method,
            params or {},
            role=self.role,  # type: ignore[arg-type]
            token=self.token,
            socket_path=self.socket_path,
            token_dir=self.token_dir,
            timeout=self.timeout,
        )
        if not resp.get("ok"):
            raise VInputError(resp.get("error", "unknown IPC error"))
        return resp.get("result")

    def mouse_move(self, x: int, y: int, style: str = "bezier") -> Any:
        return self.call("mouse.move", {"x": x, "y": y, "style": style})

    def mouse_click(self, x: int, y: int, button: str = "left") -> Any:
        return self.call("mouse.click", {"x": x, "y": y, "button": button})

    def key_type_text(self, text: str, ime: str = "auto") -> Any:
        return self.call("key.type_text", {"text": text, "ime": ime})

    def screen_screenshot(self, out: str | None = None) -> Any:
        params = {"out": out} if out else {}
        return self.call("screen.screenshot", params)

    def rag_query(self, text: str, topk: int = 5) -> Any:
        return self.call("rag.query", {"text": text, "topk": topk})

    def system_status(self) -> Any:
        return self.call("system.status")
