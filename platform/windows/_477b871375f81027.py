"""ADB transport for the forked GhostHID Android bridge.

This is an internal helper.  It keeps no long-lived ADB process of its own and
uses the Android Debug Bridge already available on the host.  The module name
is intentionally opaque.  Load it by file path with
``importlib.util.spec_from_file_location`` because the project's ``platform``
directory collides with Python's stdlib ``platform`` module.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

PACKAGE = "com.sj010.ghid"
PACKAGE_CANDIDATES = (PACKAGE, "com.sj010.ghid.debug")
SERVICE_CLASS = "com.sj010.ghid.service.HidService"
ACTIVITY_CLASS = "com.sj010.ghid.MainActivity"
RECEIVER_CLASS = "com.sj010.ghid.service.HidCommandReceiver"
SERVICE = f"{PACKAGE}/{SERVICE_CLASS}"
ACTIVITY = f"{PACKAGE}/{ACTIVITY_CLASS}"
RECEIVER = f"{PACKAGE}/{RECEIVER_CLASS}"
ACTION = "com.sj010.ghid.ACTION_CMD"
STATUS_PATH = "/sdcard/Android/data/com.sj010.ghid/files/status.json"
MAX_PATH_POINTS = 2048

_LONG_EXTRA_KEYS = {"hold_ms", "interval_ms"}

_DEVICE_STATES = {
    "device",
    "offline",
    "unauthorized",
    "authorizing",
    "recovery",
    "sideload",
    "bootloader",
}


class PhoneHidError(RuntimeError):
    """Base error for host-side HID bridge failures."""


class AdbNotFoundError(PhoneHidError):
    """The Android Debug Bridge executable could not be found."""


class AdbCommandError(PhoneHidError):
    """An ADB command exited with a non-zero status."""


class AdbDeviceError(PhoneHidError):
    """The requested phone is missing, offline, or ambiguous."""


@dataclass(frozen=True)
class AdbDevice:
    serial: str
    state: str
    description: str = ""

    @property
    def online(self) -> bool:
        return self.state == "device"


def _default_adb_candidates() -> list[str]:
    candidates: list[str] = []
    for env_name in ("VINPUT_ADB", "ANDROID_SDK_ROOT", "ANDROID_HOME"):
        value = os.environ.get(env_name)
        if not value:
            continue
        root = Path(value)
        if root.is_file():
            candidates.append(str(root))
        else:
            candidates.append(str(root / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")))
    for env_name in ("LOCALAPPDATA", "USERPROFILE"):
        base = os.environ.get(env_name)
        if not base:
            continue
        if env_name == "LOCALAPPDATA":
            candidates.append(str(Path(base) / "Android" / "Sdk" / "platform-tools" / "adb.exe"))
        else:
            candidates.append(str(Path(base) / "AppData" / "Local" / "Android" / "Sdk" / "platform-tools" / "adb.exe"))
    return candidates


def find_adb() -> str:
    """Return a usable ADB path or raise :class:`AdbNotFoundError`."""
    for candidate in _default_adb_candidates():
        if Path(candidate).is_file():
            return candidate
    found = shutil.which("adb")
    if found:
        return found
    raise AdbNotFoundError(
        "adb not found; set VINPUT_ADB or ANDROID_HOME/ANDROID_SDK_ROOT "
        "so platform-tools/adb is discoverable"
    )


def _parse_devices(output: str) -> list[AdbDevice]:
    devices: list[AdbDevice] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2 or parts[1].lower() not in _DEVICE_STATES:
            continue
        devices.append(AdbDevice(serial=parts[0], state=parts[1].lower(), description=" ".join(parts[2:])))
    return devices


def _quote_extra(key: str, value: Any) -> str:
    if isinstance(value, bool):
        return f"--ez {key} {'true' if value else 'false'}"
    if isinstance(value, int):
        return f"--{'el' if key in _LONG_EXTRA_KEYS else 'ei'} {key} {value}"
    if isinstance(value, float):
        return f"--ef {key} {value}"
    return f"--es {key} {shlex.quote(str(value))}"


def _build_broadcast_command(
    cmd: str,
    extras: Mapping[str, Any] | None = None,
    *,
    receiver: str = RECEIVER,
    action: str = ACTION,
) -> str:
    parts = [
        "am broadcast",
        "-a",
        shlex.quote(action),
        "-n",
        shlex.quote(receiver),
        "--es cmd",
        shlex.quote(cmd),
    ]
    for key, value in (extras or {}).items():
        if value is not None:
            parts.append(_quote_extra(key, value))
    return " ".join(parts)


class PhoneHidClient:
    """Small synchronous controller for the ADB-exposed GhostHID service."""

    def __init__(
        self,
        serial: str | None = None,
        adb_path: str | None = None,
        timeout: float = 10.0,
        package: str | None = None,
    ) -> None:
        self.serial = serial
        self.adb_path = adb_path
        self.timeout = timeout
        self.package = package.strip() if package else None
        self._packages: dict[str, str] = {}

    # -- low level ---------------------------------------------------------
    def _adb_binary(self) -> str:
        return self.adb_path or find_adb()

    def _run_adb(self, args: Sequence[str], timeout: float | None = None) -> str:
        command = [self._adb_binary(), *args]
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout if timeout is not None else self.timeout,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            result = subprocess.run(command, **kwargs)
        except FileNotFoundError as exc:
            raise AdbNotFoundError(f"adb executable not found: {command[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise PhoneHidError(f"adb command timed out: {' '.join(command)}") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise AdbCommandError(detail or f"adb exited with {result.returncode}")
        return result.stdout

    def _resolve_serial(self) -> str:
        devices = self.list_devices()
        if self.serial:
            for device in devices:
                if device.serial == self.serial:
                    if not device.online:
                        raise AdbDeviceError(f"adb device {self.serial} is {device.state}")
                    return device.serial
            raise AdbDeviceError(f"adb device {self.serial} was not found")
        online = [device for device in devices if device.online]
        if len(online) == 1:
            return online[0].serial
        if not online:
            raise AdbDeviceError(
                "no online adb device; connect the phone, authorize USB debugging, "
                f"or set VINPUT_ADB (states: {[(d.serial, d.state) for d in devices]})"
            )
        raise AdbDeviceError(
            "multiple adb devices; pass serial= explicitly: " + ", ".join(d.serial for d in online)
        )

    def _shell(self, serial: str, script: str) -> str:
        return self._run_adb(["-s", serial, "shell", script])

    def _resolve_package(self, serial: str) -> str:
        if self.package:
            return self.package
        cached = self._packages.get(serial)
        if cached:
            return cached
        output = self._shell(serial, "pm list packages com.sj010.ghid")
        installed = {
            line.strip().split("package:", 1)[1]
            for line in output.splitlines()
            if line.strip().startswith("package:")
        }
        for candidate in PACKAGE_CANDIDATES:
            if candidate in installed:
                self._packages[serial] = candidate
                return candidate
        raise PhoneHidError(
            "GhostHID is not installed on this device; install the APK first "
            f"(looked for: {', '.join(PACKAGE_CANDIDATES)})"
        )

    def _component(self, serial: str, class_name: str) -> str:
        return f"{self._resolve_package(serial)}/{class_name}"

    def _receiver(self, serial: str) -> str:
        return self._component(serial, RECEIVER_CLASS)

    # -- device/service ----------------------------------------------------
    def list_devices(self) -> list[AdbDevice]:
        return _parse_devices(self._run_adb(["devices", "-l"]))

    def start_service(self) -> str:
        serial = self._resolve_serial()
        component = self._component(serial, SERVICE_CLASS)
        return self._shell(serial, f"am start-foreground-service -n {shlex.quote(component)}")

    def stop_service(self) -> str:
        serial = self._resolve_serial()
        component = self._component(serial, SERVICE_CLASS)
        return self._shell(serial, f"am stopservice -n {shlex.quote(component)}")

    def broadcast(self, cmd: str, extras: Mapping[str, Any] | None = None) -> str:
        serial = self._resolve_serial()
        command = _build_broadcast_command(cmd, extras, receiver=self._receiver(serial))
        return self._shell(serial, command)

    def connect(self, address: str | None = None) -> str:
        return self.broadcast("connect", {"address": address} if address else None)

    def disconnect(self) -> str:
        return self.broadcast("disconnect")

    def open_app(self) -> str:
        serial = self._resolve_serial()
        component = self._component(serial, ACTIVITY_CLASS)
        return self._shell(serial, f"am start -n {shlex.quote(component)}")

    def open_ambient(self) -> str:
        serial = self._resolve_serial()
        component = self._component(serial, ACTIVITY_CLASS)
        return self._shell(
            serial,
            f"am start -n {shlex.quote(component)} --ez open_ambient true",
        )

    def status(self, timeout: float = 2.0) -> dict[str, Any]:
        serial = self._resolve_serial()
        package = self._resolve_package(serial)
        self.broadcast("status")
        status_path = f"/sdcard/Android/data/{package}/files/status.json"
        deadline = time.monotonic() + max(0.1, timeout)
        last_error: Exception | None = None
        while True:
            try:
                raw = self._shell(serial, f"cat {shlex.quote(status_path)}")
                data = json.loads(raw)
                if isinstance(data, dict):
                    return data
            except (PhoneHidError, json.JSONDecodeError) as exc:
                last_error = exc
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        raise PhoneHidError(f"GhostHID status file was unavailable: {last_error}")

    # -- HID commands ------------------------------------------------------
    def click(self, button: str = "left", count: int = 1, double: bool = False) -> str:
        button = button.strip().lower()
        if button not in {"left", "right", "middle"}:
            raise ValueError("button must be left, right, or middle")
        return self.broadcast(
            "click",
            {"button": button, "count": max(1, int(count)), "double": bool(double)},
        )

    def move(self, dx: int, dy: int, wheel: int = 0) -> str:
        return self.broadcast("move", {"dx": int(dx), "dy": int(dy), "wheel": int(wheel)})

    def move_path(self, points: Iterable[tuple[int, int]], interval_ms: int = 6) -> str:
        normalized = [(int(dx), int(dy)) for dx, dy in points]
        if len(normalized) > MAX_PATH_POINTS:
            raise ValueError(f"a mouse path is limited to {MAX_PATH_POINTS} points")
        path = ";".join(f"{dx},{dy}" for dx, dy in normalized)
        if not path:
            return ""
        return self.broadcast(
            "move_path",
            {"path": path, "interval_ms": max(0, min(50, int(interval_ms)))},
        )

    def button(self, button: str = "left", down: bool = True) -> str:
        button = button.strip().lower()
        if button not in {"left", "right", "middle"}:
            raise ValueError("button must be left, right, or middle")
        return self.broadcast("button", {"button": button, "down": bool(down)})

    def scroll(self, clicks: int) -> str:
        return self.broadcast("move", {"dx": 0, "dy": 0, "wheel": int(clicks)})

    def type_text(self, text: str) -> str:
        if not text:
            return ""
        allowed = all(ord(ch) in (9, 10, 13) or 0x20 <= ord(ch) <= 0x7E for ch in text)
        if not allowed:
            raise ValueError("the Android HID keyboard currently types printable ASCII only")
        return self.broadcast("type", {"text": text})

    def combo(self, keys: str, hold_ms: int | None = None) -> str:
        extras: dict[str, Any] = {"keys": keys}
        if hold_ms is not None:
            extras["hold_ms"] = int(hold_ms)
        return self.broadcast("combo", extras)

    def raw_report(self, payload_hex: str, report_id: int | None = None, hold_ms: int = 60) -> str:
        clean = "".join(payload_hex.split())
        if not clean or len(clean) % 2:
            raise ValueError("payload_hex must contain an even number of hex digits")
        try:
            bytes.fromhex(clean)
        except ValueError as exc:
            raise ValueError("payload_hex is not valid hexadecimal") from exc
        extras: dict[str, Any] = {"hex": clean, "hold_ms": int(hold_ms)}
        if report_id is not None:
            extras["id"] = int(report_id)
        return self.broadcast("raw", extras)


def _load_hint() -> str:
    return (
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        "path = Path(r'D:\\virtual_screen_use\\virtual_screen_use\\platform\\windows\\_477b871375f81027.py')\n"
        "spec = importlib.util.spec_from_file_location('_vinput_phone_hid', path)\n"
        "hid = importlib.util.module_from_spec(spec); sys.modules[spec.name] = hid\n"
        "spec.loader.exec_module(hid)\n"
        "phone = hid.PhoneHidClient()"
    )


__all__ = [
    "PhoneHidClient",
    "PhoneHidError",
    "AdbNotFoundError",
    "AdbCommandError",
    "AdbDeviceError",
    "find_adb",
    "PACKAGE",
    "PACKAGE_CANDIDATES",
    "SERVICE",
    "ACTIVITY",
    "RECEIVER",
    "ACTION",
    "STATUS_PATH",
    "MAX_PATH_POINTS",
]
