"""JSON Lines IPC server & client over Unix domain socket."""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import socketserver
import threading
import uuid
from typing import Any

from .kernel import AgentKernel
from .session import Role, read_token


class _ThreadingUnixStreamServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class IPCServer:
    """Exposes AgentKernel over a Unix domain socket speaking JSON Lines."""

    def __init__(self, kernel: AgentKernel, socket_path: str | Path | None = None) -> None:
        self.kernel = kernel
        self.socket_path = str(socket_path or kernel.config.socket_path)
        self._server: _ThreadingUnixStreamServer | None = None
        self._thread: threading.Thread | None = None

    def _make_handler(self) -> type[socketserver.StreamRequestHandler]:
        kernel = self.kernel

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                for raw in self.rfile:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    req_id = None
                    try:
                        req = json.loads(line)
                        req_id = req.get("id")
                        auth = req.get("auth")
                        method = str(req.get("method", ""))
                        params = req.get("params") or {}
                        if not isinstance(params, dict):
                            resp = {"id": req_id, "ok": False, "error": "params must be a JSON object"}
                        else:
                            role = kernel.sessions.authenticate(auth)
                            if role is None:
                                resp = {"id": req_id, "ok": False, "error": "unauthorized: invalid or missing token"}
                            elif not kernel.sessions.is_allowed(role, method):
                                resp = {
                                    "id": req_id,
                                    "ok": False,
                                    "error": f"forbidden: role '{role}' cannot invoke '{method}'",
                                }
                            else:
                                result = kernel.dispatch(method, params, role=role)
                                if isinstance(result, dict) and result.get("ok") is False:
                                    # Operation-level failure (dry_run / permission_required /
                                    # blocked / unsupported / error): never report outer success.
                                    resp = {
                                        "id": req_id,
                                        "ok": False,
                                        "error": str(result.get("error") or f"operation failed: {result.get('status', 'error')}"),
                                        "status": result.get("status"),
                                        "result": result,
                                    }
                                else:
                                    resp = {"id": req_id, "ok": True, "result": result}
                    except Exception as exc:
                        resp = {"id": req_id, "ok": False, "error": str(exc)}
                    self.wfile.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                    self.wfile.flush()

        return Handler

    def start(self, background: bool = False) -> None:
        sock = Path(self.socket_path)
        if sock.exists():
            sock.unlink()
        self._server = _ThreadingUnixStreamServer(self.socket_path, self._make_handler())
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError:
            pass
        if background:
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
        else:
            try:
                self._server.serve_forever()
            finally:
                self.stop()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        sock = Path(self.socket_path)
        if sock.exists():
            try:
                sock.unlink()
            except OSError:
                pass


def send_ipc_request(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    role: Role = "script",
    token: str | None = None,
    socket_path: str = "/tmp/vinput-agent.sock",
    token_dir: str = "/tmp/vinput-agent-tokens",
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Send one JSON Lines request to the running kernel IPC server."""
    auth_token = token or read_token(role, token_dir)
    req_id = f"req-{uuid.uuid4().hex[:8]}"
    payload = {
        "id": req_id,
        "method": method,
        "params": params or {},
        "auth": auth_token,
    }
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(socket_path)
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n" in chunk:
                break
    raw = b"".join(chunks).decode("utf-8", errors="replace").splitlines()[0]
    return json.loads(raw)
