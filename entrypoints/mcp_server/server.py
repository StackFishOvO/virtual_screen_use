"""MCP Server entrypoint over stdio and HTTP/SSE.

All tool and resource calls go strictly through the kernel IPC bus using the
scoped `mcp` token, so `input.intercept_*`, `security.*`, `display.create`, and
`display.set_primary` are never exposed to AI clients.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys
from typing import Any

from core.config import DEFAULT_SOCKET_PATH, DEFAULT_TOKEN_DIR
from core.ipc_server import send_ipc_request

# Common MCP tools available on every platform (same names, same parameters).
MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "screen_screenshot",
        "description": "[只读] Capture the current target display PNG (base64); macOS virtual display, Windows primary fallback.",
        "inputSchema": {"type": "object", "properties": {"out": {"type": "string"}, "virtual": {"type": "boolean"}}},
        "_method": "screen.screenshot",
    },
    {
        "name": "screen_ocr",
        "description": "[只读] Return latest keyframe OCR text and confidence.",
        "inputSchema": {"type": "object", "properties": {}},
        "_method": "ocr.latest",
    },
    {
        "name": "screen_keyframes",
        "description": "[只读] Return recent N keyframe metadata entries.",
        "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 10}}},
        "_method": "screen.keyframes",
    },
    {
        "name": "screen_stream_status",
        "description": "[只读] Return direct video-stream status (DXGI shared-output capture, buffer, fps, keyframe/OCR and event counters).",
        "inputSchema": {"type": "object", "properties": {}},
        "_method": "screen.stream_status",
    },
    {
        "name": "screen_stream_frame",
        "description": "[只读] Return the latest direct-capture preview frame as base64 JPEG (buffer frame).",
        "inputSchema": {
            "type": "object",
            "properties": {"include_image": {"type": "boolean", "default": True}},
        },
        "_method": "screen.stream_frame",
    },
    {
        "name": "screen_stream_keyframes",
        "description": "[只读] Return recent video-stream keyframe metadata (reason, diff, OCR text, confidence) from the buffer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 20},
                "include_image": {"type": "boolean", "default": False},
            },
        },
        "_method": "screen.stream_keyframes",
    },
    {
        "name": "screen_stream_events",
        "description": "[只读] Return recent video-stream events: foreground-window changes, keyframes, and observed mouse/keyboard input.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 200},
                "since_ms": {"type": "integer"},
            },
        },
        "_method": "screen.stream_events",
    },
    {
        "name": "screen_stream_activity",
        "description": "[只读] Return a timestamped summary of what the user did while the direct video stream was capturing (window changes, visual changes/OCR, input events).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 200},
                "since_ms": {"type": "integer"},
            },
        },
        "_method": "screen.stream_activity",
    },
    {
        "name": "rag_query",
        "description": "[只读] Query indexed keyframes by OCR text.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}, "topk": {"type": "integer", "default": 5}},
            "required": ["text"],
        },
        "_method": "rag.query",
    },
    {
        "name": "mouse_move",
        "description": "[写] Move cursor to (x, y) using Bézier trajectory by default.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "style": {"type": "string", "enum": ["bezier", "linear"], "default": "bezier"},
                "motion_mode": {"type": "string", "enum": ["human", "instant"], "description": "Override configured mouse.motion_mode; instant skips animated frames."},
                "steps": {"type": "integer", "minimum": 2, "description": "Override the number of path frames."},
            },
            "required": ["x", "y"],
        },
        "_method": "mouse.move",
    },
    {
        "name": "mouse_click",
        "description": "[写] Move smoothly to (x, y) and click the mouse button.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "button": {"type": "string", "enum": ["left", "right"], "default": "left"},
                "motion_mode": {"type": "string", "enum": ["human", "instant"], "description": "Override configured mouse.motion_mode; instant skips the approach path."},
                "steps": {"type": "integer", "minimum": 2, "description": "Override the number of approach frames."},
            },
        },
        "_method": "mouse.click",
    },
    {
        "name": "mouse_drag",
        "description": "[写] Drag along a Bézier path from (from_x, from_y) to (to_x, to_y).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_x": {"type": "integer"},
                "from_y": {"type": "integer"},
                "to_x": {"type": "integer"},
                "to_y": {"type": "integer"},
                "motion_mode": {"type": "string", "enum": ["human", "instant"], "description": "Override configured mouse.motion_mode; instant skips animated frames."},
                "steps": {"type": "integer", "minimum": 2, "description": "Override the number of drag frames."},
            },
            "required": ["from_x", "from_y", "to_x", "to_y"],
        },
        "_method": "mouse.drag",
    },
    {
        "name": "mouse_wheel",
        "description": "[写] Scroll the mouse wheel by delta_y notches (positive = up/away, negative = down) and optional delta_x notches (positive = right).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "delta_y": {"type": "integer", "default": 1},
                "delta_x": {"type": "integer", "default": 0},
            },
        },
        "_method": "mouse.wheel",
    },
    {
        "name": "key_type_text",
        "description": "[写] Type mixed Chinese/English text. ime='auto' uses Wubi when available and otherwise falls back to Unicode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "ime": {"type": "string", "enum": ["auto", "wubi", "english"], "default": "auto"},
            },
            "required": ["text"],
        },
        "_method": "key.type_text",
    },
    {
        "name": "key_combo",
        "description": "[写] Trigger a key combination such as ['Ctrl', 'C'].",
        "inputSchema": {
            "type": "object",
            "properties": {"keys": {"type": "array", "items": {"type": "string"}}},
            "required": ["keys"],
        },
        "_method": "key.combo",
    },
    {
        "name": "ime_switch",
        "description": "[写] Switch input method state between 'wubi' and 'english'.",
        "inputSchema": {
            "type": "object",
            "properties": {"target": {"type": "string", "enum": ["wubi", "english"]}},
            "required": ["target"],
        },
        "_method": "ime.switch",
    },
    {
        "name": "macro_run",
        "description": "[写] Execute a registered macro by name.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
        "_method": "macro.run",
    },
    {
        "name": "macro_register",
        "description": "[写] Register a named macro sequence.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "steps": {"type": "array"}},
            "required": ["name", "steps"],
        },
        "_method": "macro.register",
    },
    {
        "name": "kinematics_get",
        "description": "[只读] Get aggregated motion kinematics statistics JSON.",
        "inputSchema": {"type": "object", "properties": {}},
        "_method": "kinematics.get",
    },
    {
        "name": "wait_ms",
        "description": "[只读] Wait for specified milliseconds.",
        "inputSchema": {
            "type": "object",
            "properties": {"ms": {"type": "integer"}},
            "required": ["ms"],
        },
        "_method": "system.wait",
    },
    {
        "name": "system_status",
        "description": "[只读] Return platform, capability, display/input/IME and kernel status.",
        "inputSchema": {"type": "object", "properties": {}},
        "_method": "system.status",
    },
    {
        "name": "display_status",
        "description": "[只读] Return display target/status (Windows uses primary fallback; macOS uses a virtual display).",
        "inputSchema": {"type": "object", "properties": {}},
        "_method": "display.status",
    },
    {
        "name": "input_status",
        "description": "[只读] Return input interception status for the declared mode.",
        "inputSchema": {"type": "object", "properties": {}},
        "_method": "input.status",
    },
    {
        "name": "mouse_position",
        "description": "[只读] Return the current cursor position.",
        "inputSchema": {"type": "object", "properties": {}},
        "_method": "mouse.position",
    },
]

TOOL_METHOD_MAP = {t["name"]: t["_method"] for t in MCP_TOOLS}

MCP_RESOURCES = [
    {"uri": "vinput://kinematics", "name": "Kinematics", "mimeType": "application/json"},
    {"uri": "vinput://keyframes/latest", "name": "Latest Keyframes", "mimeType": "application/json"},
    {"uri": "vinput://status", "name": "Kernel Status", "mimeType": "application/json"},
]


def _public_tools() -> list[dict[str, Any]]:
    return [{k: v for k, v in t.items() if k != "_method"} for t in MCP_TOOLS]


def handle_rpc(
    req: dict[str, Any],
    socket_path: str = DEFAULT_SOCKET_PATH,
    token_dir: str = DEFAULT_TOKEN_DIR,
) -> dict[str, Any] | None:
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "serverInfo": {"name": "vinput-agent", "version": "0.2.0"},
                "capabilities": {"tools": {}, "resources": {}},
            },
        }

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _public_tools()}}

    if method == "tools/call":
        name = str(params.get("name", ""))
        args = params.get("arguments") or {}
        ipc_method = TOOL_METHOD_MAP.get(name)
        if not ipc_method:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"unknown tool: {name}"},
            }
        resp = send_ipc_request(
            ipc_method,
            args,
            role="mcp",
            socket_path=socket_path,
            token_dir=token_dir,
        )
        if not resp.get("ok"):
            text = str(resp.get("error", "error"))
            if resp.get("result") is not None:
                text = json.dumps(
                    {"error": text, "status": resp.get("status"), "result": resp.get("result")},
                    ensure_ascii=False,
                )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": text}],
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "isError": False,
                "content": [{"type": "text", "text": json.dumps(resp.get("result"), ensure_ascii=False)}],
            },
        }

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": MCP_RESOURCES}}

    if method == "resources/read":
        uri = str(params.get("uri", ""))
        if uri == "vinput://kinematics":
            resp = send_ipc_request("kinematics.get", {}, role="mcp", socket_path=socket_path, token_dir=token_dir)
        elif uri == "vinput://keyframes/latest":
            resp = send_ipc_request("screen.keyframes", {"limit": 10}, role="mcp", socket_path=socket_path, token_dir=token_dir)
        elif uri == "vinput://status":
            resp = send_ipc_request("system.status", {}, role="mcp", socket_path=socket_path, token_dir=token_dir)
        else:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"unknown resource: {uri}"}}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(resp.get("result") if resp.get("ok") else {"error": resp.get("error")}, ensure_ascii=False),
                    }
                ]
            },
        }

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"method not found: {method}"}}


def serve_stdio(socket_path: str = DEFAULT_SOCKET_PATH, token_dir: str = DEFAULT_TOKEN_DIR) -> None:
    # JSON-RPC over stdio is UTF-8 regardless of the Windows console code page.
    for stream, kwargs in ((sys.stdin, {"encoding": "utf-8"}), (sys.stdout, {"encoding": "utf-8"})):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(**kwargs)
            except (ValueError, OSError):
                pass
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            req = json.loads(text)
            resp = handle_rpc(req, socket_path=socket_path, token_dir=token_dir)
        except Exception as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def serve_sse(
    port: int = 8765,
    host: str = "127.0.0.1",
    socket_path: str = DEFAULT_SOCKET_PATH,
    token_dir: str = DEFAULT_TOKEN_DIR,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            req = json.loads(raw)
            resp = handle_rpc(req, socket_path=socket_path, token_dir=token_dir) or {"ok": True}
            body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    print(f"[mcp-sse] listening on http://{host}:{port}", file=sys.stderr)
    ThreadingHTTPServer((host, port), Handler).serve_forever()
