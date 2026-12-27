"""JSON Lines IPC server & client over Unix domain socket (POSIX) or Named Pipe (Windows)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import socketserver
import sys
import threading
import time
import uuid
from typing import Any

from .config import DEFAULT_SOCKET_PATH, DEFAULT_TOKEN_DIR
from .kernel import AgentKernel
from .session import Role, read_token

_IS_WINDOWS = sys.platform == "win32"

if not _IS_WINDOWS:
    class _ThreadingUnixStreamServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = True
else:
    _ThreadingUnixStreamServer = None  # type: ignore[assignment,misc]


def _handle_ipc_line(kernel: AgentKernel, line: str) -> dict[str, Any]:
    """Process one JSON Lines IPC request against ``kernel`` and return the response dict."""
    req_id = None
    try:
        req = json.loads(line)
        req_id = req.get("id")
        auth = req.get("auth")
        method = str(req.get("method", ""))
        params = req.get("params") or {}
        if not isinstance(params, dict):
            return {"id": req_id, "ok": False, "error": "params must be a JSON object"}
        role = kernel.sessions.authenticate(auth)
        if role is None:
            return {"id": req_id, "ok": False, "error": "unauthorized: invalid or missing token"}
        if not kernel.sessions.is_allowed(role, method):
            return {
                "id": req_id,
                "ok": False,
                "error": f"forbidden: role '{role}' cannot invoke '{method}'",
            }
        result = kernel.dispatch(method, params, role=role)
        if isinstance(result, dict) and result.get("ok") is False:
            return {
                "id": req_id,
                "ok": False,
                "error": str(result.get("error") or f"operation failed: {result.get('status', 'error')}"),
                "status": result.get("status"),
                "result": result,
            }
        return {"id": req_id, "ok": True, "result": result}
    except Exception as exc:
        return {"id": req_id, "ok": False, "error": str(exc)}


def _normalize_pipe_name(path: str) -> str:
    """Convert a POSIX-style socket path or pipe name into a Windows named pipe path."""
    if path.startswith("\\\\.\\pipe\\"):
        return path
    name = Path(path).name or "vinput-agent"
    if name.endswith(".sock"):
        name = name[:-5]
    return f"\\\\.\\pipe\\{name}"


class _WinNamedPipeServer:
    """Minimal multi-threaded Windows Named Pipe server speaking JSON Lines."""

    PIPE_ACCESS_DUPLEX = 0x00000003
    PIPE_TYPE_BYTE = 0x00000000
    PIPE_READMODE_BYTE = 0x00000000
    PIPE_WAIT = 0x00000000
    PIPE_UNLIMITED_INSTANCES = 255
    INVALID_HANDLE_VALUE = -1
    ERROR_PIPE_CONNECTED = 535

    def __init__(self, pipe_name: str, kernel: AgentKernel) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._wintypes = wintypes
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.pipe_name = _normalize_pipe_name(pipe_name)
        self.kernel = kernel
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._threads: list[threading.Thread] = []

    def _create_pipe(self) -> int:
        handle = self._k32.CreateNamedPipeW(
            self.pipe_name,
            self.PIPE_ACCESS_DUPLEX,
            self.PIPE_TYPE_BYTE | self.PIPE_READMODE_BYTE | self.PIPE_WAIT,
            self.PIPE_UNLIMITED_INSTANCES,
            65536,
            65536,
            0,
            None,
        )
        return int(handle)

    def _serve_client(self, handle: int) -> None:
        ctypes = self._ctypes
        wintypes = self._wintypes
        buf = ctypes.create_string_buffer(65536)
        bytes_read = wintypes.DWORD(0)
        bytes_written = wintypes.DWORD(0)
        acc = b""
        try:
            while not self._stop_event.is_set():
                ok = self._k32.ReadFile(handle, buf, len(buf), ctypes.byref(bytes_read), None)
                if not ok or bytes_read.value == 0:
                    break
                acc += buf.raw[: bytes_read.value]
                while b"\n" in acc:
                    raw_line, acc = acc.split(b"\n", 1)
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    resp = _handle_ipc_line(self.kernel, line)
                    out = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
                    self._k32.WriteFile(handle, out, len(out), ctypes.byref(bytes_written), None)
                    self._k32.FlushFileBuffers(handle)
        finally:
            self._k32.DisconnectNamedPipe(handle)
            self._k32.CloseHandle(handle)

    def serve_forever(self) -> None:
        while not self._stop_event.is_set():
            handle = self._create_pipe()
            if handle == self.INVALID_HANDLE_VALUE:
                self._ready_event.set()
                time.sleep(0.05)
                continue
            self._ready_event.set()
            connected = bool(self._k32.ConnectNamedPipe(handle, None))
            if not connected:
                err = self._ctypes.get_last_error()
                if err != self.ERROR_PIPE_CONNECTED:
                    self._k32.CloseHandle(handle)
                    continue
            if self._stop_event.is_set():
                self._k32.CloseHandle(handle)
                break
            t = threading.Thread(target=self._serve_client, args=(handle,), daemon=True)
            t.start()
            self._threads.append(t)

    def shutdown(self) -> None:
        self._stop_event.set()
        # Unblock ConnectNamedPipe by briefly connecting a dummy client.
        try:
            h = self._k32.CreateFileW(self.pipe_name, 0xC0000000, 0, None, 3, 0, None)
            if h != self.INVALID_HANDLE_VALUE:
                self._k32.CloseHandle(h)
        except Exception:
            pass

    def server_close(self) -> None:
        pass


class IPCServer:
    """Exposes AgentKernel over a Unix domain socket (POSIX) or Named Pipe (Windows) speaking JSON Lines."""

    def __init__(self, kernel: AgentKernel, socket_path: str | Path | None = None) -> None:
        self.kernel = kernel
        raw_path = str(socket_path or kernel.config.socket_path)
        self.socket_path = _normalize_pipe_name(raw_path) if _IS_WINDOWS else raw_path
        self._server: Any = None
        self._thread: threading.Thread | None = None

    def _make_handler(self) -> type[socketserver.StreamRequestHandler]:
        kernel = self.kernel

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                for raw in self.rfile:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    resp = _handle_ipc_line(kernel, line)
                    self.wfile.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                    self.wfile.flush()

        return Handler

    def start(self, background: bool = False) -> None:
        if _IS_WINDOWS:
            self._server = _WinNamedPipeServer(self.socket_path, self.kernel)
        else:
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
            if _IS_WINDOWS and hasattr(self._server, "_ready_event"):
                self._server._ready_event.wait(timeout=2.0)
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
        if not _IS_WINDOWS:
            sock = Path(self.socket_path)
            if sock.exists():
                try:
                    sock.unlink()
                except OSError:
                    pass


def _send_win_named_pipe(pipe_name: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    GENERIC_READ_WRITE = 0xC0000000
    OPEN_EXISTING = 3
    INVALID_HANDLE_VALUE = -1

    target = _normalize_pipe_name(pipe_name)
    deadline = time.monotonic() + timeout
    handle = INVALID_HANDLE_VALUE
    while time.monotonic() < deadline:
        handle = int(k32.CreateFileW(target, GENERIC_READ_WRITE, 0, None, OPEN_EXISTING, 0, None))
        if handle != INVALID_HANDLE_VALUE:
            break
        k32.WaitNamedPipeW(target, 100)
        time.sleep(0.02)
    if handle == INVALID_HANDLE_VALUE:
        raise TimeoutError(f"Could not connect to named pipe {target}")

    try:
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        written = wintypes.DWORD(0)
        k32.WriteFile(handle, data, len(data), ctypes.byref(written), None)
        k32.FlushFileBuffers(handle)

        buf = ctypes.create_string_buffer(65536)
        read_n = wintypes.DWORD(0)
        chunks: list[bytes] = []
        while True:
            ok = k32.ReadFile(handle, buf, len(buf), ctypes.byref(read_n), None)
            if not ok or read_n.value == 0:
                break
            chunks.append(buf.raw[: read_n.value])
            if b"\n" in chunks[-1]:
                break
        raw = b"".join(chunks).decode("utf-8", errors="replace").splitlines()[0]
        return json.loads(raw)
    finally:
        k32.CloseHandle(handle)


def send_ipc_request(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    role: Role = "script",
    token: str | None = None,
    socket_path: str = DEFAULT_SOCKET_PATH,
    token_dir: str = DEFAULT_TOKEN_DIR,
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
    if _IS_WINDOWS:
        return _send_win_named_pipe(socket_path, payload, timeout)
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
