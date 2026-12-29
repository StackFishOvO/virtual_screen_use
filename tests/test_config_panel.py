"""Unit tests for the native configuration panel helpers."""

from __future__ import annotations

from pathlib import Path
import unittest

from core.config import AgentConfig, config_to_dict
from entrypoints.gui import config_panel, mirror_panel


class ConfigPanelHelperTests(unittest.TestCase):
    def test_all_fields_round_trip_from_default_config(self) -> None:
        flat = config_panel.flatten_config(config_to_dict(AgentConfig()))
        for spec in config_panel.FIELD_SPECS:
            self.assertIn(spec.key, flat)
            self.assertIsNotNone(flat[spec.key], spec.key)
        self.assertEqual(flat["virtual_width"], 1920)
        self.assertEqual(flat["recording_mode"], "time")

    def test_payload_parses_values_and_normalizes_backend(self) -> None:
        payload = config_panel.build_update_payload(
            {
                "virtual_width": "2560",
                "frame_diff_threshold": "0.2",
                "ocr_languages": "chi_sim, eng",
                "url_whitelist": "localhost\nexample.com",
                "mouse_min_duration_ms": "100",
                "mouse_max_duration_ms": "500",
                "inject_backend": "stealth",
                "exit_hotkey": "Shift+Delete",
                "rate_limit_qps": "2.5",
            }
        )
        self.assertEqual(payload["virtual_width"], 2560)
        self.assertEqual(payload["frame_diff_threshold"], 0.2)
        self.assertEqual(payload["ocr_languages"], ["chi_sim", "eng"])
        self.assertEqual(payload["url_whitelist"], ["localhost", "example.com"])
        self.assertEqual(payload["mouse_min_duration_ms"], 100.0)
        self.assertEqual(payload["inject_backend"], "interception")
        self.assertEqual(payload["exit_hotkey"], "Shift+Delete")
        self.assertEqual(payload["rate_limit_qps"], 2.5)

    def test_changed_payload_skips_unchanged_values(self) -> None:
        current = config_panel.flatten_config(config_to_dict(AgentConfig()))
        self.assertEqual(
            config_panel.build_changed_payload({"virtual_width": "1920", "refresh": "60"}, current),
            {},
        )
        changed = config_panel.build_changed_payload(
            {"virtual_width": "2560", "refresh": "60"}, current
        )
        self.assertEqual(changed, {"virtual_width": 2560})

    def test_invalid_values_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            config_panel.build_update_payload({"virtual_width": "10"})
        with self.assertRaises(ValueError):
            config_panel.build_update_payload(
                {"mouse_min_duration_ms": "1000", "mouse_max_duration_ms": "500"}
            )
        with self.assertRaises(ValueError):
            config_panel.build_update_payload({"inject_backend": "bogus"})
        with self.assertRaises(ValueError):
            config_panel.build_update_payload({"ocr_languages": " , "})
        with self.assertRaises(ValueError):
            config_panel.build_update_payload({"exit_hotkey": "not-a-key"})

    def test_icon_assets_exist_and_tray_actions_include_config(self) -> None:
        from entrypoints.gui.icon_assets import default_icon_path, default_png_icon_path

        self.assertTrue(Path(default_icon_path()).is_file())
        self.assertTrue(Path(default_png_icon_path()).is_file())
        actions = set(mirror_panel.TRAY_MENU_ACTIONS.values())
        for expected in ("show", "hide", "exit", "config", "open_config", "view_stream", "view_events"):
            self.assertIn(expected, actions)


if __name__ == "__main__":
    unittest.main()
