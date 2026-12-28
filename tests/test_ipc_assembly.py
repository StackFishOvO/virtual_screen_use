"""End-to-end integration tests for the assembled vinput-agent."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from core import AgentConfig, AgentKernel, IPCServer, send_ipc_request
from entrypoints.cli.main import run_script_file
from entrypoints.mcp_server.server import handle_rpc
from sdk.python.vinput_agent import Client, VInputError


class TestIPCAssembly(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.socket_path = str(tmp / "vinput.sock")
        self.token_dir = str(tmp / "tokens")
        cfg = AgentConfig(
            socket_path=self.socket_path,
            token_dir=self.token_dir,
            baseline_path=str(tmp / "baseline.json"),
            auth_file=str(tmp / "auth.json"),
            dry_run=True,
        )
        self.kernel = AgentKernel(cfg)
        self.server = IPCServer(self.kernel, self.socket_path)
        self.server.start(background=True)

    def tearDown(self) -> None:
        self.server.stop()
        self._tmp.cleanup()

    def test_auth_and_role_whitelists(self) -> None:
        # Missing/bad token rejected
        bad = send_ipc_request(
            "system.status",
            token="invalid-token",
            socket_path=self.socket_path,
            token_dir=self.token_dir,
        )
        self.assertFalse(bad["ok"])
        self.assertIn("unauthorized", bad["error"])

        # Script cannot access security.* or input.intercept_*
        for forbidden in ("security.status", "input.intercept_on", "display.create"):
            resp = send_ipc_request(
                forbidden,
                role="script",
                socket_path=self.socket_path,
                token_dir=self.token_dir,
            )
            self.assertFalse(resp["ok"], f"script should not call {forbidden}")
            self.assertIn("forbidden", resp["error"])

        # MCP cannot access security.*, input.intercept_*, display.create
        for forbidden in ("security.status", "input.intercept_on", "display.create", "display.set_primary"):
            resp = send_ipc_request(
                forbidden,
                role="mcp",
                socket_path=self.socket_path,
                token_dir=self.token_dir,
            )
            self.assertFalse(resp["ok"], f"mcp should not call {forbidden}")
            self.assertIn("forbidden", resp["error"])

        # GUI has full access
        gui_sec = send_ipc_request(
            "security.status",
            role="gui",
            socket_path=self.socket_path,
            token_dir=self.token_dir,
        )
        self.assertTrue(gui_sec["ok"])
        self.assertTrue(gui_sec["result"]["fingerprint_ok"])

    def test_kernel_methods_and_exit_lockout(self) -> None:
        # Dry-run hardware actions must NOT masquerade as success.
        d = send_ipc_request("display.create", {"width": 1920, "height": 1080}, role="gui", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertFalse(d["ok"])
        self.assertEqual(d["result"]["status"], "dry_run")
        self.assertIsNone(d["result"]["display_id"])
        sp = send_ipc_request("display.set_primary", {}, role="gui", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertFalse(sp["ok"])
        self.assertEqual(sp["result"]["status"], "dry_run")
        io = send_ipc_request("input.intercept_on", {"mode": "both"}, role="gui", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertFalse(io["ok"])
        self.assertEqual(io["result"]["status"], "dry_run")
        self.assertFalse(io["result"]["active"])
        st = send_ipc_request("input.status", {}, role="script", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertTrue(st["ok"])
        self.assertFalse(st["result"]["active"])
        self.assertTrue(st["result"]["dry_run"])

        # Mouse / key path planning still works, but nothing is injected in dry-run.
        mv = send_ipc_request("mouse.move", {"x": 500, "y": 300, "style": "bezier"}, role="script", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertFalse(mv["ok"])
        self.assertEqual(mv["status"], "dry_run")
        self.assertGreater(mv["result"]["path_len"], 1)
        self.assertEqual(mv["result"]["injected"], False)

        ty = send_ipc_request("key.type_text", {"text": "你好world"}, role="script", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertFalse(ty["ok"])
        self.assertEqual(ty["status"], "dry_run")
        self.assertEqual(ty["result"]["injected_len"], 0)
        self.assertEqual(ty["result"]["planned_len"], 7)
        segs = ty["result"]["segments"]
        self.assertEqual(segs[0]["kind"], "chinese")
        self.assertEqual(segs[0]["steps"][0]["mode"], "wubi")
        self.assertEqual(segs[0]["steps"][0]["keys"], "wqiy ")
        self.assertEqual(segs[1]["kind"], "english")

        # English-only mode rejects Chinese instead of pretending Unicode is English.
        bad_lang = send_ipc_request("key.type_text", {"text": "你好", "ime": "english"}, role="script", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertFalse(bad_lang["ok"])
        self.assertIn("english", bad_lang["error"])

        # Macro register & execute: dry-run hardware step stops honestly.
        reg = send_ipc_request(
            "macro.register",
            {"name": "demo_click", "steps": [{"action": "mouse.click", "params": {"x": 120, "y": 80}}]},
            role="script",
            socket_path=self.socket_path,
            token_dir=self.token_dir,
        )
        self.assertTrue(reg["ok"])
        run = send_ipc_request("macro.run", {"name": "demo_click"}, role="script", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertFalse(run["ok"])
        self.assertEqual(run["result"]["status"], "dry_run")
        self.assertEqual(run["result"]["executed"], 0)

        # A macro containing only non-hardware methods still executes.
        send_ipc_request(
            "macro.register",
            {"name": "safe_wait", "steps": [{"action": "system.wait", "params": {"ms": 1}}]},
            role="script",
            socket_path=self.socket_path,
            token_dir=self.token_dir,
        )
        run_safe = send_ipc_request("macro.run", {"name": "safe_wait"}, role="script", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertTrue(run_safe["ok"])
        self.assertEqual(run_safe["result"]["executed"], 1)

        # Verify face stub returns false (reserved channel).
        face = send_ipc_request("security.verify_face", {}, role="gui", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertFalse(face["ok"])
        self.assertFalse(face["result"]["ok"])

        # Correct password exits intercept
        ok_exit = send_ipc_request("security.exit_request", {"password": "0000"}, role="gui", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertTrue(ok_exit["ok"])
        self.assertTrue(ok_exit["result"]["ok"])
        self.assertFalse(ok_exit["result"]["intercept_active"])

        # 5 wrong passwords trigger lockout
        for i in range(4):
            bad = send_ipc_request("security.exit_request", {"password": "1234"}, role="gui", socket_path=self.socket_path, token_dir=self.token_dir)
            self.assertFalse(bad["ok"])
            self.assertFalse(bad["result"]["ok"])
            self.assertFalse(bad["result"]["locked"])
        fifth = send_ipc_request("security.exit_request", {"password": "1234"}, role="gui", socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertFalse(fifth["ok"])
        self.assertTrue(fifth["result"]["locked"])

    def test_mcp_server_rpc(self) -> None:
        init = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertEqual(init["result"]["serverInfo"]["name"], "vinput-agent")

        tools = handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, socket_path=self.socket_path, token_dir=self.token_dir)
        tool_names = [t["name"] for t in tools["result"]["tools"]]
        self.assertEqual(len(tool_names), 24)
        for expected in (
            "screen_screenshot",
            "screen_stream_status",
            "screen_stream_frame",
            "screen_stream_keyframes",
            "screen_stream_events",
            "screen_stream_activity",
            "rag_query",
            "system_status",
            "display_status",
            "input_status",
            "mouse_wheel",
            "mouse_position",
        ):
            self.assertIn(expected, tool_names)
        self.assertNotIn("security_status", tool_names)

        # In dry-run, screenshot must not fake a PNG: MCP surfaces an error with dry_run status.
        shot = handle_rpc(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "screen_screenshot", "arguments": {}}},
            socket_path=self.socket_path,
            token_dir=self.token_dir,
        )
        self.assertTrue(shot["result"]["isError"])
        payload = json.loads(shot["result"]["content"][0]["text"])
        self.assertEqual(payload["status"], "dry_run")
        self.assertIsNone(payload["result"]["png_base64"])

        # Wheel injection is a hardware write; in dry-run it must report the
        # planned delta honestly instead of claiming it was injected.
        wheel = handle_rpc(
            {"jsonrpc": "2.0", "id": 30, "method": "tools/call", "params": {"name": "mouse_wheel", "arguments": {"delta_y": -2, "delta_x": 1}}},
            socket_path=self.socket_path,
            token_dir=self.token_dir,
        )
        self.assertTrue(wheel["result"]["isError"])
        wheel_payload = json.loads(wheel["result"]["content"][0]["text"])
        self.assertEqual(wheel_payload["status"], "dry_run")
        self.assertFalse(wheel_payload["result"]["injected"])
        self.assertEqual(wheel_payload["result"]["delta_y"], -2)
        self.assertEqual(wheel_payload["result"]["delta_x"], 1)

        # A non-hardware MCP tool succeeds normally.
        waited = handle_rpc(
            {"jsonrpc": "2.0", "id": 31, "method": "tools/call", "params": {"name": "wait_ms", "arguments": {"ms": 1}}},
            socket_path=self.socket_path,
            token_dir=self.token_dir,
        )
        self.assertFalse(waited["result"]["isError"])
        waited_payload = json.loads(waited["result"]["content"][0]["text"])
        self.assertEqual(waited_payload["waited_ms"], 1)

        resources = handle_rpc({"jsonrpc": "2.0", "id": 4, "method": "resources/list"}, socket_path=self.socket_path, token_dir=self.token_dir)
        uris = [r["uri"] for r in resources["result"]["resources"]]
        self.assertEqual(uris, ["vinput://kinematics", "vinput://keyframes/latest", "vinput://status"])

        res_read = handle_rpc(
            {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "vinput://status"}},
            socket_path=self.socket_path,
            token_dir=self.token_dir,
        )
        status_json = json.loads(res_read["result"]["contents"][0]["text"])
        self.assertIn("modules", status_json)

    def test_script_batch_and_python_sdk(self) -> None:
        # Non-hardware flow executes sequentially in dry-run.
        flow = Path(self._tmp.name) / "flow.vs"
        flow.write_text(
            "\n".join([
                json.dumps({"method": "mouse.position"}),
                json.dumps({"method": "kinematics.get"}),
                json.dumps({"method": "wait_ms", "ms": 1}),
            ]) + "\n",
            encoding="utf-8",
        )
        rc = run_script_file(flow, socket_path=self.socket_path, token_dir=self.token_dir)
        self.assertEqual(rc, 0)

        # Dry-run hardware flow must stop on error and create no file.
        shot_out = Path(self._tmp.name) / "s1.png"
        dry_flow = Path(self._tmp.name) / "dry.vs"
        dry_flow.write_text(
            "\n".join([
                json.dumps({"method": "screen.screenshot", "out": str(shot_out)}),
                json.dumps({"method": "mouse.click", "x": 320, "y": 180}),
            ]) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(run_script_file(dry_flow, socket_path=self.socket_path, token_dir=self.token_dir), 1)
        self.assertFalse(shot_out.exists())

        # Stop-on-error when calling forbidden method
        bad_flow = Path(self._tmp.name) / "bad.vs"
        bad_flow.write_text(
            "\n".join([
                json.dumps({"method": "security.status"}),
                json.dumps({"method": "mouse.click", "x": 10, "y": 10}),
            ]) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(run_script_file(bad_flow, socket_path=self.socket_path, token_dir=self.token_dir), 1)

        # Python SDK round-trip: non-hardware call works, dry-run hardware call raises.
        c = Client.connect(socket_path=self.socket_path, token_dir=self.token_dir, role="script")
        status = c.system_status()
        self.assertIn("modules", status)
        with self.assertRaises(VInputError):
            c.mouse_move(200, 150, style="bezier")
        with self.assertRaises(VInputError):
            c.mouse_wheel(1)
        with self.assertRaises(VInputError):
            c.call("security.status")


if __name__ == "__main__":
    unittest.main()
