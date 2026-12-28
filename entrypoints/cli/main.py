"""Unified CLI & batch script runner for vinput-agent."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
from typing import Any

from core.config import load_config
from core.ipc_server import IPCServer, send_ipc_request
from core.kernel import AgentKernel
from entrypoints.gui.panel import serve_gui
from entrypoints.mcp_server.server import serve_sse, serve_stdio


def _coerce_value(val: str) -> Any:
    if val.lower() == "true":
        return True
    if val.lower() == "false":
        return False
    if val.startswith("[") or val.startswith("{"):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return val


def _parse_kv_args(extra: list[str]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    i = 0
    while i < len(extra):
        tok = extra[i]
        if tok.startswith("--"):
            key = tok[2:].replace("-", "_")
            if i + 1 < len(extra) and not extra[i + 1].startswith("--"):
                params[key] = _coerce_value(extra[i + 1])
                i += 2
            else:
                params[key] = True
                i += 1
        else:
            i += 1
    return params


def run_script_file(
    script_path: str | Path,
    *,
    socket_path: str,
    token_dir: str,
    continue_on_error: bool = False,
) -> int:
    path = Path(script_path)
    if not path.is_file():
        print(json.dumps({"ok": False, "error": f"script not found: {path}"}), file=sys.stderr)
        return 1
    results: list[dict[str, Any]] = []
    rc = 0
    for idx, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        item = json.loads(line)
        method = str(item.pop("method"))
        # Normalize convenience alias
        if method == "wait_ms":
            method = "system.wait"
        resp = send_ipc_request(method, item, role="script", socket_path=socket_path, token_dir=token_dir)
        results.append({"line": idx, "method": method, "response": resp})
        if not resp.get("ok"):
            rc = 1
            if not continue_on_error:
                break
    print(json.dumps({"ok": rc == 0, "executed": len(results), "results": results}, ensure_ascii=False, indent=2))
    return rc


def _install_stop_handlers(stop_event: threading.Event) -> dict[int, Any]:
    previous: dict[int, Any] = {}

    def _handler(signum: int, frame: Any) -> None:
        _ = (signum, frame)
        stop_event.set()

    sigs = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        sigs.append(signal.SIGBREAK)
    for sig in sigs:
        try:
            previous[sig] = signal.signal(sig, _handler)
        except (ValueError, OSError):
            pass
    return previous


def _restore_signal_handlers(previous: dict[int, Any]) -> None:
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def _serve_cli_repl(socket_path: str, token_dir: str, stop_event: threading.Event) -> None:
    """Minimal interactive CLI entry (step 10): reads `method [json-params]` lines from stdin."""
    print(
        json.dumps({"event": "cli_ready", "hint": "type: <method> [json-params]  (or 'quit')"}),
        flush=True,
    )
    for raw in sys.stdin:
        if stop_event.is_set():
            break
        line = raw.strip()
        if not line:
            continue
        if line in ("quit", "exit"):
            break
        params: dict[str, Any] = {}
        if line.startswith("{"):
            try:
                req = json.loads(line)
                method = str(req.get("method", ""))
                params = req.get("params") or {}
            except Exception as exc:
                print(json.dumps({"ok": False, "error": f"invalid JSON: {exc}"}), flush=True)
                continue
        else:
            parts = line.split(None, 1)
            method = parts[0]
            if len(parts) > 1:
                try:
                    params = json.loads(parts[1])
                except json.JSONDecodeError:
                    params = _parse_kv_args(parts[1].split())
        try:
            resp = send_ipc_request(method, params, role="gui", socket_path=socket_path, token_dir=token_dir)
        except Exception as exc:
            resp = {"ok": False, "error": str(exc)}
        print(json.dumps(resp, ensure_ascii=False), flush=True)
    stop_event.set()


def _spawn_mirror_panel(cfg: Any) -> None:
    """Launch the tray/mirror control panel as a separate desktop process."""
    if sys.platform != "win32" or cfg.dry_run:
        return
    if os.environ.get("VINPUT_NO_MIRROR_PANEL"):
        return
    args = [sys.executable, "-m", "entrypoints.cli.main"]
    if getattr(cfg, "config_path", None):
        args.extend(["--config", str(cfg.config_path)])
    args.extend(
        [
            "panel",
            "--socket-path",
            str(cfg.socket_path),
            "--token-dir",
            str(cfg.token_dir),
        ]
    )
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    try:
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
    except OSError:
        # The daemon must remain usable even if the desktop panel cannot start.
        pass


def run_daemon(cfg: Any, *, pin: str | None, entry: str, mcp_transport: str, mcp_port: int, gui_port: int) -> int:
    """Run the §7.1 lifecycle, start IPC (step 9) and open the requested entry (step 10)."""
    # MCP stdio uses stdout for JSON-RPC, so daemon control messages must go to stderr.
    control_stream = sys.stderr if (entry == "mcp" and mcp_transport == "stdio") else sys.stdout
    kernel = AgentKernel(cfg)
    kernel.entry = entry
    start_res = kernel.start(pin=pin)
    if not start_res.get("ok"):
        print(
            json.dumps({"ok": False, "event": "daemon_start_failed", **start_res}, ensure_ascii=False),
            file=control_stream,
            flush=True,
        )
        print(f"[vinput-agent] startup refused: {start_res.get('error')}", file=sys.stderr, flush=True)
        return 2

    server = IPCServer(kernel, cfg.socket_path)
    try:
        server.start(background=True)
    except Exception as exc:
        kernel.stop()
        print(
            json.dumps({"ok": False, "event": "ipc_start_failed", "error": str(exc)}, ensure_ascii=False),
            file=control_stream,
            flush=True,
        )
        return 3

    # Mark step 9 complete in the startup record.
    for step in kernel.startup_steps:
        if step.get("step") == 9:
            step["status"] = "listening"
    kernel._log_event("ipc_listening", {"socket": cfg.socket_path})

    stop_event = threading.Event()
    previous_handlers = _install_stop_handlers(stop_event)

    print(
        json.dumps(
            {
                "ok": True,
                "event": "daemon_ready",
                "socket": cfg.socket_path,
                "token_dir": cfg.token_dir,
                "dry_run": cfg.dry_run,
                "entry": entry,
                "state": kernel.state,
                "fingerprint_ok": kernel.fingerprint_ok,
                "steps": [{"step": s["step"], "name": s.get("name"), "status": s.get("status")} for s in kernel.startup_steps],
                "watchdog": kernel.watchdog_status(),
            },
            ensure_ascii=False,
        ),
        file=control_stream,
        flush=True,
    )

    # A virtual display must always have a renderer.  The panel is a separate
    # desktop process so it can be closed/reopened from the system tray without
    # touching the daemon's lifetime.
    _spawn_mirror_panel(cfg)

    rc = 0
    try:
        if entry == "daemon":
            while not stop_event.wait(0.5):
                pass
        elif entry == "cli":
            _serve_cli_repl(cfg.socket_path, cfg.token_dir, stop_event)
        elif entry == "mcp":
            if mcp_transport == "stdio":
                serve_stdio(socket_path=cfg.socket_path, token_dir=cfg.token_dir)
            else:
                serve_sse(port=mcp_port, socket_path=cfg.socket_path, token_dir=cfg.token_dir)
        elif entry == "gui":
            serve_gui(port=gui_port, socket_path=cfg.socket_path, token_dir=cfg.token_dir)
        elif entry == "all":
            # "all": IPC + GUI panel + MCP SSE stream (MCP stdio cannot share stdin with the daemon).
            t_gui = threading.Thread(
                target=serve_gui,
                kwargs={"port": gui_port, "socket_path": cfg.socket_path, "token_dir": cfg.token_dir},
                name="vscreen-gui",
                daemon=True,
            )
            t_mcp = threading.Thread(
                target=serve_sse,
                kwargs={"port": mcp_port, "socket_path": cfg.socket_path, "token_dir": cfg.token_dir},
                name="vscreen-mcp-sse",
                daemon=True,
            )
            t_gui.start()
            t_mcp.start()
            while not stop_event.wait(0.5):
                pass
        else:
            raise ValueError(f"unknown entry: {entry}")
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        _restore_signal_handlers(previous_handlers)
        server.stop()
        stop_res = kernel.stop()
        print(
            json.dumps({"ok": True, "event": "daemon_stopped", **stop_res}, ensure_ascii=False),
            file=control_stream,
            flush=True,
        )
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="vinput-agent", description="Unified AI desktop proxy")
    ap.add_argument("--config", default=None, help="Path to config.yaml or config.json")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_daemon = sub.add_parser("daemon", help="Run §7.1 lifecycle, start IPC and optional entrypoints")
    p_daemon.add_argument("--live", action="store_true", help="Disable dry-run and invoke real native adapters")
    p_daemon.add_argument("--pin", default=None, help="4-digit PIN used to create auth.json on first live start")
    p_daemon.add_argument(
        "--entry",
        default="daemon",
        choices=["daemon", "cli", "mcp", "gui", "all"],
        help="Entry point to open after startup (step 10). 'all' = IPC + GUI + MCP SSE.",
    )
    p_daemon.add_argument("--mcp-transport", default=None, choices=["stdio", "sse"])
    p_daemon.add_argument("--mcp-port", type=int, default=None)
    p_daemon.add_argument("--gui-port", type=int, default=None)

    p_cli = sub.add_parser("cli", help="Send a single IPC command")
    p_cli.add_argument("method", help="Kernel method, e.g. mouse.move or system.status")
    p_cli.add_argument("--role", default="script", choices=["gui", "mcp", "script"])
    p_cli.add_argument("--human", action="store_true", help="Print human-readable output")

    p_script = sub.add_parser("script", help="Batch script commands")
    s_sub = p_script.add_subparsers(dest="script_cmd", required=True)
    p_run = s_sub.add_parser("run", help="Run a JSON Lines .vs script")
    p_run.add_argument("path")
    p_run.add_argument("--continue-on-error", action="store_true")

    p_mcp = sub.add_parser("mcp", help="Start MCP server")
    p_mcp.add_argument("--transport", default="stdio", choices=["stdio", "sse"])
    p_mcp.add_argument("--port", type=int, default=8765)

    p_gui = sub.add_parser("gui", help="Start standalone GUI control panel")
    p_gui.add_argument("--port", type=int, default=8766)

    p_panel = sub.add_parser("panel", help="Start the tray icon + mirror preview control panel")
    p_panel.add_argument("--socket-path", default=None)
    p_panel.add_argument("--token-dir", default=None)

    args, extra = ap.parse_known_args(argv)
    cfg = load_config(args.config)

    if args.cmd == "daemon":
        if args.live:
            cfg.dry_run = False
        entry = args.entry
        mcp_transport = args.mcp_transport or ("sse" if entry == "all" else cfg.mcp_transport)
        mcp_port = args.mcp_port or cfg.mcp_sse_port
        gui_port = args.gui_port or cfg.gui_port
        return run_daemon(cfg, pin=args.pin, entry=entry, mcp_transport=mcp_transport, mcp_port=mcp_port, gui_port=gui_port)

    if args.cmd == "cli":
        params = _parse_kv_args(extra)
        resp = send_ipc_request(
            args.method,
            params,
            role=args.role,
            socket_path=cfg.socket_path,
            token_dir=cfg.token_dir,
        )
        if args.human:
            status = "OK" if resp.get("ok") else "ERROR"
            print(f"[{status}] {args.method}: {resp.get('result') if resp.get('ok') else resp.get('error')}")
        else:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0 if resp.get("ok") else 1

    if args.cmd == "script" and args.script_cmd == "run":
        return run_script_file(
            args.path,
            socket_path=cfg.socket_path,
            token_dir=cfg.token_dir,
            continue_on_error=args.continue_on_error,
        )

    if args.cmd == "mcp":
        if args.transport == "stdio":
            serve_stdio(socket_path=cfg.socket_path, token_dir=cfg.token_dir)
        else:
            serve_sse(port=args.port, socket_path=cfg.socket_path, token_dir=cfg.token_dir)
        return 0

    if args.cmd == "gui":
        serve_gui(port=args.port, socket_path=cfg.socket_path, token_dir=cfg.token_dir)
        return 0

    if args.cmd == "panel":
        from entrypoints.gui.mirror_panel import serve_mirror_panel

        return serve_mirror_panel(
            socket_path=args.socket_path or cfg.socket_path,
            token_dir=args.token_dir or cfg.token_dir,
        )

    return 1


if __name__ == "__main__":
    sys.exit(main())
