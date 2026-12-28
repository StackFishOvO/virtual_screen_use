"""Lightweight Python SDK wrapping the vinput-agent IPC protocol.

Works on both POSIX (Unix domain socket) and Windows (named pipe).  Every
method is a thin wrapper around the same kernel method used by the MCP server,
so behaviour and naming stay identical across platforms and entry points.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from typing import Any

# Allow running from a checkout without installing the project.
_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

if sys.platform == "win32":
    DEFAULT_SOCKET_PATH = r"\\.\pipe\vinput-agent"
    DEFAULT_TOKEN_DIR = str(Path(tempfile.gettempdir()) / "vinput-agent-tokens")
else:
    DEFAULT_SOCKET_PATH = "/tmp/vinput-agent.sock"
    DEFAULT_TOKEN_DIR = "/tmp/vinput-agent-tokens"


class VInputError(RuntimeError):
    """Raised when the kernel IPC server returns ok=false."""

    def __init__(self, message: str, *, status: str | None = None, result: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.result = result


class Client:
    """Thin JSON Lines IPC client; contains no business logic."""

    def __init__(
        self,
        socket_path: str = DEFAULT_SOCKET_PATH,
        token: str | None = None,
        token_dir: str = DEFAULT_TOKEN_DIR,
        role: str = "script",
        timeout: float = 30.0,
    ) -> None:
        self.socket_path = socket_path
        self.token_dir = token_dir
        self.role = role
        self.token = token or (Path(token_dir) / f"{role}.token").read_text(encoding="utf-8").strip()
        self.timeout = timeout

    @classmethod
    def connect(
        cls,
        socket_path: str = DEFAULT_SOCKET_PATH,
        token_dir: str = DEFAULT_TOKEN_DIR,
        role: str = "script",
        timeout: float = 30.0,
    ) -> "Client":
        return cls(socket_path=socket_path, token_dir=token_dir, role=role, timeout=timeout)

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
            raise VInputError(
                resp.get("error", "unknown IPC error"),
                status=resp.get("status"),
                result=resp.get("result"),
            )
        return resp.get("result")

    # -- display / platform ------------------------------------------------
    def display_status(self) -> Any:
        return self.call("display.status")

    def input_status(self) -> Any:
        return self.call("input.status")

    def system_status(self) -> Any:
        return self.call("system.status")

    # -- mouse -------------------------------------------------------------
    def mouse_move(self, x: int, y: int, style: str = "bezier") -> Any:
        return self.call("mouse.move", {"x": x, "y": y, "style": style})

    def mouse_click(self, x: int | None = None, y: int | None = None, button: str = "left") -> Any:
        params: dict[str, Any] = {"button": button}
        if x is not None and y is not None:
            params.update({"x": x, "y": y})
        return self.call("mouse.click", params)

    def mouse_drag(self, from_x: int, from_y: int, to_x: int, to_y: int) -> Any:
        return self.call("mouse.drag", {"from_x": from_x, "from_y": from_y, "to_x": to_x, "to_y": to_y})

    def mouse_wheel(self, delta_y: int = 1, delta_x: int = 0) -> Any:
        return self.call("mouse.wheel", {"delta_y": int(delta_y), "delta_x": int(delta_x)})

    def mouse_position(self) -> Any:
        return self.call("mouse.position")

    # -- keyboard ----------------------------------------------------------
    def key_type_text(self, text: str, ime: str = "auto") -> Any:
        return self.call("key.type_text", {"text": text, "ime": ime})

    def key_press(self, scan_code: int, down: bool = True) -> Any:
        return self.call("key.press", {"scan_code": int(scan_code), "down": bool(down)})

    def key_combo(self, keys: list[str]) -> Any:
        return self.call("key.combo", {"keys": keys})

    # -- IME ---------------------------------------------------------------
    def ime_switch(self, target: str = "english") -> Any:
        return self.call("ime.switch", {"target": target})

    # -- screen / OCR / RAG ------------------------------------------------
    def screen_screenshot(self, out: str | None = None, virtual: bool = False) -> Any:
        params: dict[str, Any] = {}
        if out:
            params["out"] = out
        if virtual:
            params["virtual"] = True
        return self.call("screen.screenshot", params)

    def screen_keyframes(self, limit: int = 10) -> Any:
        return self.call("screen.keyframes", {"limit": limit})

    def ocr_latest(self) -> Any:
        return self.call("ocr.latest")

    def ocr_run(self, image_path: str | None = None) -> Any:
        return self.call("ocr.run", {"image_path": image_path} if image_path else {})

    def rag_query(self, text: str, topk: int = 5) -> Any:
        return self.call("rag.query", {"text": text, "topk": topk})

    # -- macros / kinematics ----------------------------------------------
    def macro_register(self, name: str, steps: list[dict[str, Any]]) -> Any:
        return self.call("macro.register", {"name": name, "steps": steps})

    def macro_run(self, name: str) -> Any:
        return self.call("macro.run", {"name": name})

    def macro_list(self) -> Any:
        return self.call("macro.list")

    def kinematics_get(self) -> Any:
        return self.call("kinematics.get")

    def kinematics_import(self, path: str) -> Any:
        return self.call("kinematics.import", {"path": str(path)})

    def kinematics_export(self, path: str) -> Any:
        return self.call("kinematics.export", {"path": str(path)})

    def system_wait(self, ms: int) -> Any:
        return self.call("system.wait", {"ms": ms})


# Short aliases kept for convenient scripting.
AgentClient = Client
__all__ = ["Client", "AgentClient", "VInputError", "DEFAULT_SOCKET_PATH", "DEFAULT_TOKEN_DIR"]
