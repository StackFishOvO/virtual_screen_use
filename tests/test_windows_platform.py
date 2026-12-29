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

    def test_mouse_wheel_uses_send_input(self) -> None:
        res = self.adapter.mouse_wheel(2, -1)
        self.assertTrue(res["ok"])
        self.assertEqual(res["delta_y"], 2)
        self.assertEqual(res["delta_x"], -1)
        self.assertEqual(self.mock_user32.SendInput.call_count, 1)
        sent = self.mock_user32.SendInput.call_args.args
        self.assertEqual(sent[0], 2)  # vertical + horizontal wheel events
        bad = self.adapter.mouse_wheel(0, 0)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["status"], "error")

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


class TestDisplayConfigHelper(unittest.TestCase):
    def _dc(self):
        return sys.modules["_vinput_win_platform_test.display_win"].displayconfig_win

    def test_mode_index_decoding(self) -> None:
        dc = self._dc()
        self.assertEqual(dc._mode_index(0x0001FFFF, 0x9), 1)
        self.assertEqual(dc._mode_index(0x00030005, 0x9), 3)
        self.assertIsNone(dc._mode_index(0xFFFFFFFF, 0x0))
        self.assertEqual(dc._mode_index(2, 0x0), 2)

    def test_apply_positions_promotes_virtual_primary(self) -> None:
        dc = self._dc()
        paths = (dc._DISPLAYCONFIG_PATH_INFO * 2)()
        modes = (dc._DISPLAYCONFIG_MODE_INFO * 4)()
        # path 0: physical source starts at (0, 0); path 1: VDD at (960, 0).
        for index, mode_index in ((0, 1), (1, 3)):
            paths[index].sourceInfo.modeInfoIdx = (mode_index << 16) | 0xFFFF
            paths[index].flags = 0x9
        modes[1].infoType = dc.DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE
        modes[1].u.sourceMode.width = 960
        modes[1].u.sourceMode.height = 1080
        modes[1].u.sourceMode.position.x = 0
        modes[1].u.sourceMode.position.y = 0
        modes[3].infoType = dc.DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE
        modes[3].u.sourceMode.width = 1280
        modes[3].u.sourceMode.height = 800
        modes[3].u.sourceMode.position.x = 960
        modes[3].u.sourceMode.position.y = 0
        user32 = MagicMock()
        user32.SetDisplayConfig.return_value = 0
        monitors = [
            {"device": r"\\.\DISPLAY1", "x": 0, "y": 0, "width": 960, "height": 1080},
            {"device": r"\\.\DISPLAY8", "x": 960, "y": 0, "width": 1280, "height": 800},
        ]
        entries = [
            {
                "device": r"\\.\DISPLAY8",
                "x": 0,
                "y": 0,
                "width": 1280,
                "height": 800,
                "primary": True,
            },
            {
                "device": r"\\.\DISPLAY1",
                "x": 1280,
                "y": 0,
                "primary": False,
            },
        ]
        with patch.object(
            dc,
            "_query_active_display_config",
            return_value=(paths, modes, 2, 4, None),
        ):
            ok, error, notes = dc.apply_positions(user32, monitors, entries)
        self.assertTrue(ok)
        self.assertIsNone(error)
        self.assertEqual(notes, [])
        self.assertEqual(
            (modes[3].u.sourceMode.position.x, modes[3].u.sourceMode.position.y),
            (0, 0),
        )
        self.assertEqual(
            (modes[1].u.sourceMode.position.x, modes[1].u.sourceMode.position.y),
            (1280, 0),
        )
        self.assertEqual(user32.SetDisplayConfig.call_count, 2)
        validate_flags = user32.SetDisplayConfig.call_args_list[0].args[4]
        apply_flags = user32.SetDisplayConfig.call_args_list[1].args[4]
        self.assertEqual(validate_flags, 0x20 | 0x40 | 0x8000)
        self.assertEqual(apply_flags, 0x20 | 0x80 | 0x8000)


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


class TestWindowsVirtualDisplay(unittest.TestCase):
    def _make_harness(self):
        mock_user32 = MagicMock()
        mock_user32.GetSystemMetrics.side_effect = lambda idx: 1920 if idx == 0 else 1080
        vdd = MagicMock()
        vdd.available.return_value = True

        primary = {
            "id": 1,
            "primary": True,
            "x": 0,
            "y": 0,
            "width": 1920,
            "height": 1080,
            "resolution": "1920x1080",
            "device": r"\\.\DISPLAY1",
            "description": "primary",
            "device_id": "",
            "is_virtual": False,
        }
        virtual = {
            "id": 2,
            "primary": False,
            "x": 1920,
            "y": 0,
            "width": 1920,
            "height": 1080,
            "resolution": "1920x1080",
            "device": r"\\.\DISPLAY2",
            "description": "Virtual Display Driver",
            "device_id": "Root\\MttVDD",
            "is_virtual": True,
        }
        state = {"monitors": [primary]}

        def monitors_fn():
            return [dict(monitor) for monitor in state["monitors"]]

        def set_count(count):
            if int(count) > 0:
                if not any(m["device"] == virtual["device"] for m in state["monitors"]):
                    state["monitors"].append(dict(virtual))
            else:
                state["monitors"][:] = [
                    m for m in state["monitors"] if m["device"] != virtual["device"]
                ]
            return True, None

        def apply_topology(entries):
            for entry in entries:
                for monitor in state["monitors"]:
                    if monitor["device"] != entry.get("device"):
                        continue
                    monitor["x"] = int(entry.get("x", monitor["x"]))
                    monitor["y"] = int(entry.get("y", monitor["y"]))
                    if entry.get("width"):
                        monitor["width"] = int(entry["width"])
                    if entry.get("height"):
                        monitor["height"] = int(entry["height"])
            for monitor in state["monitors"]:
                monitor["primary"] = int(monitor.get("x", 0)) == 0 and int(monitor.get("y", 0)) == 0
                monitor["resolution"] = f"{monitor['width']}x{monitor['height']}"
            return True, None, []

        vdd.set_display_count.side_effect = set_count
        disp = _win.WindowsDisplayAdapter(user32=mock_user32, gdi32=MagicMock(), vdd_pipe=vdd)
        disp._monitors = MagicMock(side_effect=monitors_fn)
        disp._apply_topology = MagicMock(side_effect=apply_topology)
        return disp, vdd, state

    def test_vdd_virtual_display_lifecycle(self) -> None:
        disp, vdd, state = self._make_harness()
        created = disp.create(1920, 1080, 60)
        self.assertTrue(created["ok"])
        self.assertEqual(created["mode"], "mirror")
        self.assertFalse(created["is_primary"])
        self.assertTrue(created["is_virtual"])
        self.assertTrue(created["vdd_created"])
        self.assertEqual(created["device"], r"\\.\DISPLAY2")
        self.assertEqual(vdd.set_display_count.call_count, 1)
        self.assertEqual(vdd.set_display_count.call_args_list[0].args, (1,))
        primary_monitor = next(m for m in state["monitors"] if m["primary"])
        virtual_monitor = next(m for m in state["monitors"] if m["is_virtual"])
        self.assertEqual(primary_monitor["device"], r"\\.\DISPLAY1")
        self.assertEqual((primary_monitor["x"], primary_monitor["y"]), (0, 0))
        self.assertFalse(virtual_monitor["primary"])
        self.assertGreaterEqual(virtual_monitor["x"], 1920)

        status = disp.status()
        self.assertTrue(status["ready"])
        self.assertTrue(status["virtual_display_active"])
        self.assertTrue(status["is_virtual"])
        self.assertFalse(status["is_primary"])
        self.assertTrue(status["vdd_pipe_available"])
        self.assertEqual(status["target_device"], r"\\.\DISPLAY2")

        # The virtual display must never be promotable to the Windows primary.
        primary = disp.set_primary()
        self.assertFalse(primary["ok"])
        self.assertEqual(primary["status"], "forbidden")
        self.assertFalse(primary["is_primary"])
        self.assertEqual(primary["mode"], "mirror")
        self.assertFalse(disp.status()["is_primary"])

        destroyed = disp.destroy()
        self.assertTrue(destroyed["ok"])
        self.assertTrue(destroyed["released"])
        self.assertTrue(destroyed["baseline_restored"])
        self.assertTrue(destroyed["vdd_removed"])
        self.assertEqual([c.args[0] for c in vdd.set_display_count.call_args_list], [1, 0])
        self.assertEqual([m["device"] for m in state["monitors"]], [r"\\.\DISPLAY1"])
        self.assertFalse(disp.status()["ready"])

    def test_vdd_layout_keeps_physical_primary_and_places_virtual_right(self) -> None:
        disp, _vdd, _state = self._make_harness()
        monitors = [
            {
                "device": r"\\.\DISPLAY1",
                "x": 0,
                "y": 0,
                "width": 1920,
                "height": 1080,
                "primary": True,
                "is_virtual": False,
            },
            {
                "device": r"\\.\DISPLAY8",
                "x": 1920,
                "y": 0,
                "width": 2560,
                "height": 1440,
                "primary": False,
                "is_virtual": True,
            },
            {
                "device": r"\\.\DISPLAY3",
                "x": 4480,
                "y": 0,
                "width": 2560,
                "height": 1440,
                "primary": False,
                "is_virtual": False,
            },
        ]
        layout = disp._layout_mirror_secondary(monitors, monitors[1], target_width=1280)
        self.assertEqual(
            [entry["device"] for entry in layout],
            [r"\\.\DISPLAY1", r"\\.\DISPLAY3", r"\\.\DISPLAY8"],
        )
        self.assertEqual([entry["x"] for entry in layout], [0, 4480, 7040])
        self.assertTrue(layout[0]["primary"])
        self.assertFalse(layout[1]["primary"])
        self.assertFalse(layout[2]["primary"])
        self.assertEqual(layout[2]["width"], 1280)

    def test_vdd_destroy_removes_preexisting_virtual_monitor(self) -> None:
        disp, vdd, state = self._make_harness()
        state["monitors"].append(
            {
                "id": 2,
                "primary": False,
                "x": 1920,
                "y": 0,
                "width": 1920,
                "height": 1080,
                "resolution": "1920x1080",
                "device": r"\\.\DISPLAY2",
                "description": "Virtual Display Driver",
                "device_id": "Root\\MttVDD",
                "is_virtual": True,
            }
        )
        created = disp.create(1920, 1080, 60)
        self.assertTrue(created["ok"])
        self.assertEqual(created["mode"], "mirror")
        self.assertFalse(created["vdd_created"])
        self.assertEqual(vdd.set_display_count.call_count, 0)
        destroyed = disp.destroy()
        self.assertTrue(destroyed["ok"])
        self.assertTrue(destroyed["vdd_removed"])
        self.assertEqual([c.args[0] for c in vdd.set_display_count.call_args_list], [0])
        self.assertEqual([m["device"] for m in state["monitors"]], [r"\\.\DISPLAY1"])

    def test_apply_topology_delegates_to_displayconfig(self) -> None:
        mock_user32 = MagicMock()
        disp = _win.WindowsDisplayAdapter(user32=mock_user32, gdi32=MagicMock(), vdd_pipe=None)
        disp._real_user32 = True
        monitors = [
            {"device": r"\\.\DISPLAY1", "x": 0, "y": 0, "width": 2560, "height": 1600},
            {"device": r"\\.\DISPLAY8", "x": 2560, "y": 0, "width": 2560, "height": 1440},
        ]
        disp._monitors = MagicMock(return_value=monitors)
        entries = [
            {
                "device": r"\\.\DISPLAY8",
                "x": 0,
                "y": 0,
                "primary": True,
            },
            {
                "device": r"\\.\DISPLAY1",
                "x": 2560,
                "y": 0,
                "primary": False,
            },
        ]
        display_win_mod = sys.modules["_vinput_win_platform_test.display_win"]
        with patch.object(
            display_win_mod.displayconfig_win,
            "apply_positions",
            return_value=(True, None, []),
        ) as apply_positions:
            ok, error, _notes = disp._apply_topology(entries)
        self.assertTrue(ok)
        self.assertIsNone(error)
        apply_positions.assert_called_once()
        called_user32, called_monitors, called_entries = apply_positions.call_args.args
        self.assertIs(called_user32, mock_user32)
        self.assertEqual(called_monitors, monitors)
        self.assertEqual(called_entries, entries)
        mock_user32.ChangeDisplaySettingsExW.assert_not_called()

    def test_vdd_create_falls_back_to_current_mode_when_requested_unsupported(self) -> None:
        disp, _vdd, state = self._make_harness()
        state["monitors"].append(
            {
                "id": 3,
                "primary": False,
                "x": 3840,
                "y": 0,
                "width": 1920,
                "height": 1080,
                "resolution": "1920x1080",
                "device": r"\\.\DISPLAY3",
                "description": "secondary",
                "device_id": "",
                "is_virtual": False,
            }
        )
        current_mode = MagicMock(
            dmPelsWidth=1920, dmPelsHeight=1080, dmDisplayFrequency=60
        )
        disp._read_mode = MagicMock(return_value=current_mode)
        disp._requested_mode_supported = MagicMock(return_value=False)
        original_apply = disp._apply_topology.side_effect
        captured: list[list[dict]] = []

        def capture_and_apply(entries):
            captured.append(entries)
            return original_apply(entries)

        disp._apply_topology = MagicMock(side_effect=capture_and_apply)
        created = disp.create(1280, 720, 60)
        self.assertTrue(created["ok"])
        self.assertEqual(created["mode"], "mirror")
        self.assertFalse(created["is_primary"])
        self.assertEqual(created["width"], 1920)
        self.assertEqual(created["height"], 1080)
        self.assertEqual(created["requested_width"], 1280)
        self.assertIn("not supported by virtual display", created["note"])
        self.assertEqual(captured[0][0]["x"], 0)
        self.assertEqual(
            [entry["x"] for entry in captured[0]],
            [0, 3840, 5760],
        )
        self.assertTrue(captured[0][0]["primary"])
        self.assertFalse(captured[0][2]["primary"])

    def test_vdd_missing_monitor_falls_back_cleanly(self) -> None:
        mock_user32 = MagicMock()
        vdd = MagicMock()
        vdd.available.return_value = True
        vdd.set_display_count.return_value = (True, None)
        primary = {
            "id": 1,
            "primary": True,
            "x": 0,
            "y": 0,
            "width": 1920,
            "height": 1080,
            "resolution": "1920x1080",
            "device": r"\\.\DISPLAY1",
            "description": "primary",
            "device_id": "",
            "is_virtual": False,
        }
        disp = _win.WindowsDisplayAdapter(user32=mock_user32, gdi32=MagicMock(), vdd_pipe=vdd)
        disp._monitors = MagicMock(return_value=[dict(primary)])
        disp._wait_for_virtual_monitor = MagicMock(return_value=None)
        disp._screen_size = MagicMock(return_value=(1920, 1080))

        created = disp.create(1280, 720, 60)
        self.assertTrue(created["ok"])
        self.assertEqual(created["mode"], "primary_fallback")
        self.assertFalse(created["is_virtual"])
        self.assertTrue(created["vdd_pipe_available"])
        self.assertIn("no virtual monitor appeared", created["note"])
        self.assertEqual([c.args[0] for c in vdd.set_display_count.call_args_list], [1, 0])

    def test_vdd_pipe_client_encodes_utf16(self) -> None:
        vdd_mod = sys.modules["_vinput_win_platform_test.vdd_win"]
        client = vdd_mod.VddPipeClient()
        fake = MagicMock()
        fake.__enter__.return_value = fake
        with patch("builtins.open", return_value=fake) as opener:
            ok, error = client.send("SETDISPLAYCOUNT 1")
        self.assertTrue(ok)
        self.assertIsNone(error)
        opener.assert_called_once_with(vdd_mod.VDD_PIPE_NAME, "rb+", buffering=0)
        fake.write.assert_called_once_with("SETDISPLAYCOUNT 1".encode("utf-16-le"))
        self.assertFalse(client.send("x" * 128)[0])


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

    def test_interception_backend_missing_dll_is_honest(self) -> None:
        adapter = _win.InterceptionInputAdapter(dll_path=r"C:\nonexistent\interception.dll", user32=MagicMock())
        self.assertIsInstance(adapter, _win.InputBackend)
        probe = adapter.probe()
        self.assertFalse(probe["ok"])
        self.assertEqual(probe["status"], "unavailable")
        self.assertEqual(probe["backend"], "interception")
        res = adapter.mouse_move(100, 200)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "unavailable")

    def test_interception_backend_with_mock_dll(self) -> None:
        fake_dll = MagicMock()
        fake_dll.interception_create_context.return_value = 12345
        fake_dll.interception_is_mouse.side_effect = lambda d: 1 if d == 11 else 0
        fake_dll.interception_is_keyboard.side_effect = lambda d: 1 if d == 1 else 0
        fake_dll.interception_send.return_value = 1

        fake_user32 = MagicMock()
        fake_user32.GetSystemMetrics.side_effect = lambda idx: {0: 1920, 1: 1080, 76: 0, 77: 0, 78: 1920, 79: 1080}.get(idx, 0)
        fake_user32.MapVirtualKeyW.return_value = 0x1E

        adapter = _win.InterceptionInputAdapter(dll=fake_dll, user32=fake_user32)
        probe = adapter.probe()
        self.assertTrue(probe["ok"])
        self.assertEqual(probe["mouse_device"], 11)
        self.assertEqual(probe["keyboard_device"], 1)

        mv = adapter.mouse_move(960, 540)
        self.assertTrue(mv["ok"])
        self.assertEqual(mv["backend"], "interception")
        clk = adapter.mouse_click(100, 200, button="left")
        self.assertTrue(clk["ok"])
        wh = adapter.mouse_wheel(-3)
        self.assertTrue(wh["ok"])
        cmb = adapter.key_combo(["Ctrl", "A"])
        self.assertTrue(cmb["ok"])
        self.assertGreaterEqual(fake_dll.interception_send.call_count, 5)

    def test_input_backend_factory_and_config_default(self) -> None:
        from core.config import AgentConfig, load_config
        import tempfile

        default_adapter = _win.create_windows_input_adapter("sendinput")
        self.assertIsInstance(default_adapter, _win.WindowsInputAdapter)

        # Missing driver with allow_fallback=False stays interception & reports unavailable
        stealth_adapter = _win.create_windows_input_adapter(
            "interception", dll_path=r"C:\nonexistent\interception.dll", allow_fallback=False
        )
        self.assertEqual(stealth_adapter.backend_name, "interception")
        self.assertFalse(stealth_adapter.probe()["ok"])

        # With allow_fallback=True, falls back cleanly to WindowsInputAdapter
        fb_adapter = _win.create_windows_input_adapter(
            "interception", dll_path=r"C:\nonexistent\interception.dll", allow_fallback=True
        )
        self.assertIsInstance(fb_adapter, _win.WindowsInputAdapter)

        cfg_default = AgentConfig()
        self.assertEqual(cfg_default.inject_backend, "sendinput")
        self.assertFalse(cfg_default.stealth_fallback)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.yaml"
            p.write_text("input:\n  inject_backend: interception\n  stealth_fallback: true\n", encoding="utf-8")
            loaded = load_config(p)
            self.assertEqual(loaded.inject_backend, "interception")
            self.assertTrue(loaded.stealth_fallback)


if __name__ == "__main__":
    unittest.main()
