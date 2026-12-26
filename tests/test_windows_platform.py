"""Unit tests for Windows platform adapters and PlatformBridge('win32')."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock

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
        self.mock_user32.SetCursorPos.assert_called_with(120, 340)

        click_res = self.adapter.mouse_click(120, 340, button="right")
        self.assertTrue(click_res["ok"])
        self.assertEqual(click_res["button"], "right")
        self.assertEqual(self.mock_user32.SendInput.call_count, 1)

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


class TestWindowsDisplayAdapter(unittest.TestCase):
    def test_display_lifecycle_and_png_encoder(self) -> None:
        mock_user32 = MagicMock()
        mock_user32.GetSystemMetrics.side_effect = lambda idx: 1920 if idx == 0 else 1080
        disp = _win.WindowsDisplayAdapter(user32=mock_user32, gdi32=MagicMock())

        c = disp.create(1280, 720, 60)
        self.assertTrue(c["ok"])
        self.assertEqual(c["resolution"], "1280x720")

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
        ime = _win.WindowsIMEAdapter()
        self.assertEqual(ime.status()["current"], "english")
        self.assertEqual(ime.switch("wubi")["current"], "wubi")
        self.assertFalse(ime.switch("invalid")["ok"])

    def test_hotkey_parse_and_lifecycle(self) -> None:
        parsed = _win.parse_win_hotkey("Ctrl+Alt+Shift+Q")
        self.assertEqual(parsed["vk"], ord("Q"))
        self.assertEqual(parsed["normalized"], "ctrl+alt+shift+q")
        with self.assertRaises(ValueError):
            _win.parse_win_hotkey("Ctrl+NonExistentKey")

        hk = _win.WindowsHotkeyAdapter()
        self.assertTrue(hk.start("Ctrl+Alt+Shift+Q")["active"])
        self.assertFalse(hk.stop()["active"])


class TestPlatformBridgeWindows(unittest.TestCase):
    def test_probe_and_ime_delegation(self) -> None:
        bridge = PlatformBridge(platform_name="win32")
        caps = bridge.probe_capabilities()
        self.assertEqual(caps["platform"], "win32")
        self.assertEqual(caps["display"]["status"], "available")
        self.assertEqual(caps["input"]["status"], "available")
        self.assertEqual(caps["ime"]["status"], "available")

        self.assertEqual(bridge.switch_ime_wubi()["current"], "wubi")
        self.assertEqual(bridge.ime_status()["current"], "wubi")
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


if __name__ == "__main__":
    unittest.main()
