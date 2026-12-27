"""Unit tests for Windows platform adapters and PlatformBridge('win32')."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from platform_iface.bridge import PlatformBridge


def _load_win_module():
    win_init = REPO_ROOT / "platform" / "windows" / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        "_vinput_win_platform_test",
        win_init,
        submodule_search_locations=[str(win_init.parent)],
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_vinput_win_platform_test"] = mod
    spec.loader.exec_module(mod)
    return mod


_win = _load_win_module()


class TestWindowsInputAdapter(unittest.TestCase):
    def setUp(self) -> None:
        self.mock_user32 = MagicMock()
        self.mock_user32.SetCursorPos.return_value = 1
        self.mock_user32.GetCursorPos.return_value = 1
        self.mock_user32.SendInput.side_effect = lambda n, arr, sz: n
        self.adapter = _win.WindowsInputAdapter(user32=self.mock_user32)

    def test_mouse_move_and_click(self) -> None:
        res = self.adapter.mouse_move(120, 340)
        self.assertTrue(res["ok"])
        # Real injection uses SendInput (marked injected) instead of SetCursorPos.
        self.assertEqual(self.mock_user32.SendInput.call_count, 1)
        self.mock_user32.SetCursorPos.assert_not_called()

        click_res = self.adapter.mouse_click(120, 340, button="right")
        self.assertTrue(click_res["ok"])
        self.assertEqual(click_res["button"], "right")
        # move (1) + button down/up (1) + earlier move (1)
        self.assertEqual(self.mock_user32.SendInput.call_count, 3)

    def test_type_text_and_key_combo(self) -> None:
        t_res = self.adapter.type_text("hi中")
        self.assertTrue(t_res["ok"])
        self.assertEqual(t_res["injected_len"], 3)

        c_res = self.adapter.key_combo(["Ctrl", "C"])
        self.assertTrue(c_res["ok"])

        bad = self.adapter.key_combo(["UnknownKeyXYZ"])
        self.assertFalse(bad["ok"])

    def test_intercept_lifecycle(self) -> None:
        self.assertFalse(self.adapter.intercept_status()["active"])
        on_res = self.adapter.intercept_on("both")
        self.assertTrue(on_res["active"])
        off_res = self.adapter.intercept_off()
        self.assertFalse(off_res["active"])

    def test_target_pid_foreground_gate(self) -> None:
        self.adapter.foreground_pid = lambda: 1234
        blocked = self.adapter.check_target_pid(999)
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["foreground_pid"], 1234)
        self.assertIsNone(self.adapter.check_target_pid(1234))
        self.assertIsNone(self.adapter.check_target_pid(None))


class TestWindowsDisplayAdapter(unittest.TestCase):
    def test_display_lifecycle_and_png_encoder(self) -> None:
        mock_user32 = MagicMock()
        mock_user32.GetSystemMetrics.side_effect = lambda idx: 1920 if idx == 0 else 1080
        disp = _win.WindowsDisplayAdapter(user32=mock_user32, gdi32=MagicMock())

        c = disp.create(1280, 720, 60)
        self.assertTrue(c["ok"])
        # Windows has no built-in virtual monitor: it truthfully targets the primary display.
        self.assertEqual(c["resolution"], "1920x1080")
        self.assertEqual(c["requested_width"], 1280)
        self.assertEqual(c["mode"], "primary_fallback")
        self.assertFalse(c["is_virtual"])

        p = disp.set_primary()
        self.assertTrue(p["is_primary"])

        st = disp.status()
        self.assertTrue(st["ready"])
        self.assertEqual(st["resolution"], "1920x1080")

        # 2x2 BGRA -> valid PNG
        from platform_iface.bridge import REPO_ROOT as _R  # noqa: F401
        raw = bytes([0, 0, 255, 255] * 4)
        png = sys.modules["_vinput_win_platform_test.display_win"].encode_png_rgba(2, 2, raw)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn(b"IHDR", png)
        self.assertIn(b"IEND", png)


class TestWindowsIMEAndHotkey(unittest.TestCase):
    def test_ime_switch(self) -> None:
        ime = _win.WindowsIMEAdapter(
            layouts=[
                {"id": "0x04090409", "hkl": 0x04090409, "description": "English (United States)", "language_id": 0x0409},
                {"id": "0xE0010804", "hkl": 0xE0010804, "description": "Wubi (五笔)", "language_id": 0x0804},
            ],
            current_source_id="0x04090409",
        )
        self.assertEqual(ime.status()["current"], "english")
        switched = ime.switch("wubi")
        self.assertTrue(switched["ok"])
        self.assertEqual(switched["current"], "wubi")
        self.assertFalse(ime.switch("invalid")["ok"])

    def test_hotkey_parse_and_lifecycle(self) -> None:
        parsed = _win.parse_win_hotkey("Ctrl+Alt+Shift+Q")
        self.assertEqual(parsed["vk"], ord("Q"))
        self.assertEqual(parsed["normalized"], "ctrl+alt+shift+q")
        with self.assertRaises(ValueError):
            _win.parse_win_hotkey("Ctrl+NonExistentKey")

        hk = _win.WindowsHotkeyAdapter(user32=MagicMock())
        with patch("security.password.PasswordConfig.load", return_value=MagicMock(fail_limit=5, lock_seconds=60)):
            self.assertTrue(hk.start("unused-auth.json", "Ctrl+Alt+Shift+Q")["active"])
            self.assertFalse(hk.stop()["active"])


class TestPlatformBridgeWindows(unittest.TestCase):
    def test_probe_and_ime_delegation(self) -> None:
        bridge = PlatformBridge(platform_name="win32")
        caps = bridge.probe_capabilities()
        self.assertEqual(caps["platform"], "win32")
        self.assertEqual(caps["display"]["status"], "available")
        self.assertEqual(caps["input"]["status"], "available")
        self.assertEqual(caps["ime"]["status"], "available")

        probe = bridge.probe_capabilities()
        if probe["ime"].get("wubi_available"):
            self.assertEqual(bridge.switch_ime_wubi()["current"], "wubi")
        else:
            unavailable = bridge.switch_ime_wubi()
            self.assertFalse(unavailable["ok"])
            self.assertEqual(unavailable["status"], "unavailable")
            self.assertEqual(unavailable["current"], "english")
        self.assertEqual(bridge.restore_ime("english")["current"], "english")


class TestNewFeatures(unittest.TestCase):
    def test_config_roi_and_15fps_switches(self) -> None:
        from core.config import AgentConfig

        cfg = AgentConfig()
        self.assertEqual(cfg.vision_mode, "roi_diff")
        self.assertTrue(cfg.roi_diff_enabled)
        self.assertEqual(cfg.stream_fps, 15)
        self.assertTrue(cfg.multimodal_fallback_on_error)

    def test_humanize_typing_plan(self) -> None:
        from behavior.wubi import humanize_typing_plan

        plan = humanize_typing_plan("hello", base_interval_ms=80.0, jitter_ratio=0.2, typo_rate=0.0, seed=42)
        self.assertEqual(len(plan), 5)
        for ch, delay, is_typo in plan:
            self.assertFalse(is_typo)
            self.assertGreaterEqual(delay, 64.0)
            self.assertLessEqual(delay, 96.0)

        plan_typo = humanize_typing_plan("abcdefghij", typo_rate=0.15, seed=1)
        self.assertTrue(any(is_typo for _, _, is_typo in plan_typo))

    def test_ai_control_request_and_reclaim(self) -> None:
        adapter = _win.WindowsInputAdapter(user32=MagicMock())
        pending = adapter.request_ai_control("click login", auto_approve=False)
        self.assertEqual(pending["status"], "pending_user_approval")
        self.assertFalse(pending["granted"])

        granted = adapter.request_ai_control("click login", auto_approve=True)
        self.assertTrue(granted["granted"])

        reclaimed = adapter.reclaim_control()
        self.assertEqual(reclaimed["status"], "reclaimed")
        self.assertFalse(reclaimed["granted"])
        self.assertFalse(reclaimed["intercept_active"])

    def test_buffer_config_and_iddcx_probe(self) -> None:
        from core.config import AgentConfig

        cfg = AgentConfig()
        self.assertEqual(cfg.buffer_width, 1280)
        self.assertEqual(cfg.buffer_height, 720)

        mock_user32 = MagicMock()
        mock_user32.GetSystemMetrics.return_value = 1
        disp = _win.WindowsDisplayAdapter(user32=mock_user32, gdi32=MagicMock())
        buf = disp.set_buffer_config(frames=60, width=1600, height=900)
        self.assertEqual(buf["buffer_frames"], 60)
        self.assertEqual(buf["width"], 1600)
        self.assertEqual(buf["height"], 900)

        probe = disp.probe_iddcx()
        self.assertTrue(probe["ok"])
        self.assertFalse(probe["iddcx_present"])

    def test_virtual_screen_viewer_and_mouse_mount(self) -> None:
        from platform_iface.bridge import REPO_ROOT as _R  # noqa: F401
        viewer_cls = sys.modules["_vinput_win_platform_test.viewer_win"].VirtualScreenViewer if "_vinput_win_platform_test.viewer_win" in sys.modules else None
        if viewer_cls is None:
            import importlib.util
            spec = importlib.util.spec_from_file_location("_vinput_viewer_test", REPO_ROOT / "platform" / "windows" / "viewer_win.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            viewer_cls = mod.VirtualScreenViewer

        inp = _win.WindowsInputAdapter(user32=MagicMock())
        viewer = viewer_cls(input_adapter=inp)
        self.assertTrue(viewer.open(fullscreen=False)["open"])
        self.assertTrue(viewer.toggle_fullscreen()["fullscreen"])
        m = viewer.mount_ai_mouse("operate browser", auto_approve=True)
        self.assertTrue(m["ai_mounted"])
        u = viewer.unmount_ai_mouse()
        self.assertFalse(u["ai_mounted"])
        viewer.close()

    def test_mouse_calibration(self) -> None:
        from behavior.calibration import CalibrationTrial, compute_kinematics_profile

        trials = [
            CalibrationTrial(0, 0, 300, 0, [(100, 20), (200, 20)], duration_ms=500, hover_ms=70),
            CalibrationTrial(0, 0, 0, 400, [(15, 200)], duration_ms=400, hover_ms=90),
        ]
        prof = compute_kinematics_profile(trials)
        self.assertEqual(prof["source"], "interactive_calibration")
        self.assertEqual(prof["trials"], 2)
        self.assertGreater(prof["mouse"]["speed_mean"], 0)
        self.assertGreater(prof["mouse"]["bezier_deviation_mean"], 0)


if __name__ == "__main__":
    unittest.main()
