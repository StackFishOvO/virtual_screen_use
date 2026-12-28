"""Unit tests for the mirror control panel IPC wrapper and view options."""

from __future__ import annotations

import queue
import unittest
from unittest import mock

from entrypoints.gui import mirror_panel


class MirrorPanelViewTests(unittest.TestCase):
    def test_fit_preview_size_preserves_aspect_ratio(self) -> None:
        width, height = mirror_panel.fit_preview_size(2560, 1440, 800, 600)
        self.assertEqual((width, height), (800, 450))

    def test_format_keyframe_info_describes_event(self) -> None:
        text = mirror_panel.format_keyframe_info(
            {
                "frame_id": 7,
                "keyframe_reason": "visual_change",
                "window_title": "Google Chrome - 知乎",
                "ocr_text": "如何评价",
            }
        )
        self.assertIn("关键帧 #7", text)
        self.assertIn("visual_change", text)
        self.assertIn("Google Chrome", text)
        self.assertIn("如何评价", text)

    def test_view_source_can_switch_to_event_capture(self) -> None:
        panel = mirror_panel.MirrorPanel.__new__(mirror_panel.MirrorPanel)
        panel.source_var = mock.Mock()
        panel.source_var.get.return_value = mirror_panel.VIEW_SOURCE_LABELS[
            mirror_panel.VIEW_SOURCE_EVENTS
        ]
        panel.frame_info_var = mock.Mock()
        panel._view_mode = mirror_panel.VIEW_SOURCE_STREAM
        panel._last_event_frame_id = 12
        panel._frame_bytes = b"old-frame"
        panel._visible = False

        panel._on_view_source_changed()

        self.assertEqual(panel._view_mode, mirror_panel.VIEW_SOURCE_EVENTS)
        self.assertIsNone(panel._last_event_frame_id)
        self.assertIsNone(panel._frame_bytes)
        self.assertIn("事件抓取", panel.frame_info_var.set.call_args.args[0])

    def test_view_source_can_switch_back_to_stream(self) -> None:
        panel = mirror_panel.MirrorPanel.__new__(mirror_panel.MirrorPanel)
        panel.source_var = mock.Mock()
        panel.source_var.get.return_value = mirror_panel.VIEW_SOURCE_LABELS[
            mirror_panel.VIEW_SOURCE_STREAM
        ]
        panel.frame_info_var = mock.Mock()
        panel._view_mode = mirror_panel.VIEW_SOURCE_EVENTS
        panel._last_event_frame_id = 12
        panel._frame_bytes = b"old-frame"
        panel._visible = False

        panel._on_view_source_changed()

        self.assertEqual(panel._view_mode, mirror_panel.VIEW_SOURCE_STREAM)
        self.assertIsNone(panel._last_event_frame_id)
        self.assertIsNone(panel._frame_bytes)
        self.assertIn("实时视频", panel.frame_info_var.set.call_args.args[0])

    def test_event_source_polls_latest_keyframe_and_emits_one_event(self) -> None:
        class StopAfterOneCycle:
            checks = 0

            def is_set(self) -> bool:
                self.checks += 1
                return self.checks >= 2

            def wait(self, _timeout: float) -> None:
                return None

        panel = mirror_panel.MirrorPanel.__new__(mirror_panel.MirrorPanel)
        panel._view_mode = mirror_panel.VIEW_SOURCE_EVENTS
        panel._last_event_frame_id = None
        panel._ever_connected = False
        panel._stop = StopAfterOneCycle()
        panel.events = queue.Queue()
        responses = {
            "display.status": {"ok": True, "ready": True, "mode": "mirror"},
            "screen.stream_status": {"ok": True, "running": True, "fps": 15},
            "screen.stream_keyframes": {
                "ok": True,
                "keyframes": [
                    {
                        "frame_id": 7,
                        "keyframe_reason": "visual_change",
                        "window_title": "Google Chrome",
                        "ocr_text": "知乎首页",
                        "image_base64": "YWJj",
                    }
                ],
            },
        }

        def fake_rpc(method: str, params: dict | None = None) -> dict:
            return responses[method]

        panel._rpc = fake_rpc  # type: ignore[method-assign]
        panel._monitor_loop()

        messages = []
        while not panel.events.empty():
            messages.append(panel.events.get_nowait())
        self.assertIn(("frame", "YWJj"), messages)
        info = [value for kind, value in messages if kind == "frame_info"]
        self.assertTrue(any("关键帧 #7" in value for value in info))


class MirrorPanelRpcTests(unittest.TestCase):
    def _panel(self) -> mirror_panel.MirrorPanel:
        panel = mirror_panel.MirrorPanel.__new__(mirror_panel.MirrorPanel)
        panel.socket_path = r"\\.\pipe\test"
        panel.token_dir = "unused"
        return panel

    def test_rpc_unwraps_successful_response(self) -> None:
        response = {
            "id": "req-00000001",
            "ok": True,
            "result": {"ok": True, "ready": True, "mode": "mirror"},
        }
        with mock.patch.object(
            mirror_panel, "send_ipc_request", return_value=response
        ) as send:
            result = self._panel()._rpc("display.status")
        self.assertEqual(result, {"ok": True, "ready": True, "mode": "mirror"})
        send.assert_called_once()

    def test_rpc_surfaces_ipc_error(self) -> None:
        response = {
            "id": "req-00000002",
            "ok": False,
            "error": "forbidden: role 'gui' cannot invoke 'x'",
            "status": "forbidden",
            "result": {"ok": False, "status": "forbidden"},
        }
        with mock.patch.object(
            mirror_panel, "send_ipc_request", return_value=response
        ) as send:
            result = self._panel()._rpc("x")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "forbidden")
        self.assertIn("forbidden", result["error"])
        self.assertEqual(result["result"], {"ok": False, "status": "forbidden"})
        send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
