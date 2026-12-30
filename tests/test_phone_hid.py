"""Unit tests for the hidden ADB phone-HID transport module."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULE_PATH = REPO_ROOT / "platform" / "windows" / "_477b871375f81027.py"


def _load_hid_module():
    spec = importlib.util.spec_from_file_location("_vinput_phone_hid_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


hid = _load_hid_module()


class FakeClient(hid.PhoneHidClient):
    def __init__(
        self,
        devices: str | None = None,
        status_payload: dict | None = None,
        package: str | None = "com.sj010.ghid",
        installed: list[str] | None = None,
    ) -> None:
        super().__init__(serial="SERIAL", adb_path="adb", package=package)
        self.devices = devices if devices is not None else "List of devices attached\nSERIAL\tdevice\n"
        self.status_payload = (
            status_payload if status_payload is not None else {"connected": True, "state": "CONNECTED"}
        )
        self.installed = installed if installed is not None else ["com.sj010.ghid"]
        self.calls: list[list[str]] = []

    def _run_adb(self, args, timeout=None):
        args = list(args)
        self.calls.append(args)
        if args[:2] == ["devices", "-l"]:
            return self.devices
        if args[:3] == ["-s", "SERIAL", "shell"]:
            script = args[3]
            if script.startswith("pm list packages"):
                return "".join(f"package:{name}\n" for name in self.installed)
            if script.startswith("cat "):
                return json.dumps(self.status_payload)
            return "Broadcast completed: result=0\n"
        raise AssertionError(f"unexpected adb call: {args}")


class PhoneHidTransportTests(unittest.TestCase):
    def test_parse_devices(self) -> None:
        devices = hid._parse_devices(
            "List of devices attached\n"
            "AAA\tdevice\n"
            "BBB\tunauthorized\n"
            "CCC offline product:test model:Phone\n"
            "* daemon started\n"
        )
        self.assertEqual([(d.serial, d.state) for d in devices],
                         [("AAA", "device"), ("BBB", "unauthorized"), ("CCC", "offline")])
        self.assertTrue(devices[0].online)
        self.assertEqual(devices[2].description, "product:test model:Phone")

    def test_resolve_single_device_and_manual_serial(self) -> None:
        client = hid.PhoneHidClient(adb_path="adb")
        client._run_adb = lambda args, timeout=None: "List of devices attached\nONLY\tdevice\n"
        self.assertEqual(client._resolve_serial(), "ONLY")

        explicit = hid.PhoneHidClient(serial="SERIAL", adb_path="adb")
        explicit._run_adb = lambda args, timeout=None: "List of devices attached\nSERIAL\tdevice\n"
        self.assertEqual(explicit._resolve_serial(), "SERIAL")

    def test_missing_and_ambiguous_devices_raise(self) -> None:
        none = hid.PhoneHidClient(adb_path="adb")
        none._run_adb = lambda args, timeout=None: "List of devices attached\nAAA\tunauthorized\n"
        with self.assertRaises(hid.AdbDeviceError):
            none._resolve_serial()

        many = hid.PhoneHidClient(adb_path="adb")
        many._run_adb = lambda args, timeout=None: "List of devices attached\nAAA\tdevice\nBBB\tdevice\n"
        with self.assertRaises(hid.AdbDeviceError) as ctx:
            many._resolve_serial()
        self.assertIn("multiple", str(ctx.exception))

    def test_broadcast_quoting_and_typed_extras(self) -> None:
        command = hid._build_broadcast_command(
            "type",
            {"text": "a b'c", "count": 2, "down": False},
        )
        self.assertIn("--es cmd type", command)
        self.assertIn("--es text 'a b'\"'\"'c'", command)
        self.assertIn("--ei count 2", command)
        self.assertIn("--ez down false", command)

    def test_type_text_validation(self) -> None:
        client = FakeClient()
        self.assertEqual(client.type_text(""), "")
        with self.assertRaises(ValueError):
            client.type_text("中文")
        with self.assertRaises(ValueError):
            client.type_text("\x00")

    def test_move_path_and_buttons(self) -> None:
        client = FakeClient()
        client.move_path([(1, 2), (3, -4)], interval_ms=99)
        script = client.calls[-1][3]
        self.assertIn("--es cmd move_path", script)
        self.assertIn("--es path '1,2;3,-4'", script)
        self.assertIn("--el interval_ms 50", script)

        client.button("left", True)
        self.assertIn("--es cmd button", client.calls[-1][3])
        self.assertIn("--ez down true", client.calls[-1][3])

        with self.assertRaises(ValueError):
            client.move_path([(0, 0)] * (hid.MAX_PATH_POINTS + 1))

    def test_status_and_open_ambient(self) -> None:
        client = FakeClient(status_payload={"connected": True, "state": "CONNECTED"})
        self.assertEqual(client.status(timeout=0.2), {"connected": True, "state": "CONNECTED"})
        self.assertTrue(any("cat " in call[3] for call in client.calls if len(call) > 3))

        client.open_ambient()
        self.assertEqual(
            client.calls[-1][3],
            "am start -n com.sj010.ghid/com.sj010.ghid.MainActivity --ez open_ambient true",
        )

    def test_debug_package_detection_and_components(self) -> None:
        client = FakeClient(package=None, installed=["com.sj010.ghid.debug"])
        self.assertEqual(client.status(timeout=0.2), {"connected": True, "state": "CONNECTED"})
        commands = [call[3] for call in client.calls if len(call) > 3]
        self.assertTrue(
            any("/sdcard/Android/data/com.sj010.ghid.debug/files/status.json" in command for command in commands)
        )
        client.open_ambient()
        self.assertEqual(
            client.calls[-1][3],
            "am start -n com.sj010.ghid.debug/com.sj010.ghid.MainActivity --ez open_ambient true",
        )
        client.click()
        self.assertIn(
            "com.sj010.ghid.debug/com.sj010.ghid.service.HidCommandReceiver",
            client.calls[-1][3],
        )

    def test_click_and_raw_validation(self) -> None:
        client = FakeClient()
        with self.assertRaises(ValueError):
            client.click("back")
        client.click("middle", count=2)
        self.assertIn("--es button middle", client.calls[-1][3])
        self.assertIn("--ei count 2", client.calls[-1][3])
        with self.assertRaises(ValueError):
            client.raw_report("abc")
        client.raw_report("01 00 00 00", report_id=2, hold_ms=25)
        self.assertIn("--es hex 01000000", client.calls[-1][3])
        self.assertIn("--ei id 2", client.calls[-1][3])
        self.assertIn("--el hold_ms 25", client.calls[-1][3])

    def test_broadcast_uses_requested_serial(self) -> None:
        client = FakeClient()
        client.move(3, -2, 1)
        call = client.calls[-1]
        self.assertEqual(call[:3], ["-s", "SERIAL", "shell"])
        self.assertIn("--es cmd move", call[3])
        self.assertIn("--ei dx 3", call[3])
        self.assertIn("--ei dy -2", call[3])
        self.assertIn("--ei wheel 1", call[3])


if __name__ == "__main__":
    unittest.main()
