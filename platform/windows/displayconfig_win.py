"""Win32 DisplayConfig helpers for changing monitor topology.

Windows 11 24H2 rejects the legacy ``ChangeDisplaySettingsExW`` staging
approach (``CDS_SET_PRIMARY`` returns ``DISP_CHANGE_FAILED``) used by the
project before.  ``QueryDisplayConfig`` / ``SetDisplayConfig`` accepts a
complete supplied topology and correctly switches the primary display when
the desired source modes place the new primary at (0, 0).

The helper only changes source-mode positions and leaves resolution/target
modes untouched.  If an entry requests a different width or height than the
current mode, it returns an explicit error rather than silently ignoring it.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any


QDC_ONLY_ACTIVE_PATHS = 0x00000002
QDC_VIRTUAL_MODE_AWARE = 0x00000010
SDC_USE_SUPPLIED_DISPLAY_CONFIG = 0x00000020
SDC_VALIDATE = 0x00000040
SDC_APPLY = 0x00000080
SDC_VIRTUAL_MODE_AWARE = 0x00008000
DISPLAYCONFIG_PATH_SUPPORT_VIRTUAL_MODE = 0x00000008
DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE = 1
DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME = 2
DISPLAYCONFIG_OUTPUT_TECHNOLOGY_INTERNAL = 0x80000000

_ERROR_NAMES = {
    5: "ERROR_ACCESS_DENIED",
    31: "ERROR_GEN_FAILURE",
    50: "ERROR_NOT_SUPPORTED",
    87: "ERROR_INVALID_PARAMETER",
    122: "ERROR_INSUFFICIENT_BUFFER",
}


def _error_description(code: int) -> str:
    name = _ERROR_NAMES.get(int(code))
    return f"{code}: {name}" if name else str(code)


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _RATIONAL(ctypes.Structure):
    _fields_ = [("Numerator", wintypes.UINT), ("Denominator", wintypes.UINT)]


class _POINTL(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _RECTL(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _DISPLAYCONFIG_2DREGION(ctypes.Structure):
    _fields_ = [("cx", wintypes.UINT), ("cy", wintypes.UINT)]


class _DISPLAYCONFIG_VIDEO_SIGNAL_INFO(ctypes.Structure):
    _fields_ = [
        ("pixelRate", ctypes.c_uint64),
        ("hSyncFreq", _RATIONAL),
        ("vSyncFreq", _RATIONAL),
        ("activeSize", _DISPLAYCONFIG_2DREGION),
        ("totalSize", _DISPLAYCONFIG_2DREGION),
        ("videoStandard", wintypes.UINT),
        ("scanLineOrdering", wintypes.UINT),
    ]


class _DISPLAYCONFIG_TARGET_MODE(ctypes.Structure):
    _fields_ = [("targetVideoSignalInfo", _DISPLAYCONFIG_VIDEO_SIGNAL_INFO)]


class _DISPLAYCONFIG_SOURCE_MODE(ctypes.Structure):
    _fields_ = [
        ("width", wintypes.UINT),
        ("height", wintypes.UINT),
        ("pixelFormat", wintypes.UINT),
        ("position", _POINTL),
    ]


class _DISPLAYCONFIG_DESKTOP_IMAGE_INFO(ctypes.Structure):
    _fields_ = [
        ("PathSourceSize", _POINTL),
        ("DesktopImageRegion", _RECTL),
        ("DesktopImageClip", _RECTL),
    ]


class _DISPLAYCONFIG_MODE_INFO_UNION(ctypes.Union):
    _fields_ = [
        ("targetMode", _DISPLAYCONFIG_TARGET_MODE),
        ("sourceMode", _DISPLAYCONFIG_SOURCE_MODE),
        ("desktopImageInfo", _DISPLAYCONFIG_DESKTOP_IMAGE_INFO),
    ]


class _DISPLAYCONFIG_MODE_INFO(ctypes.Structure):
    _fields_ = [
        ("infoType", wintypes.UINT),
        ("id", wintypes.UINT),
        ("adapterId", _LUID),
        ("u", _DISPLAYCONFIG_MODE_INFO_UNION),
    ]


class _DISPLAYCONFIG_PATH_SOURCE_INFO(ctypes.Structure):
    _fields_ = [
        ("adapterId", _LUID),
        ("id", wintypes.UINT),
        ("modeInfoIdx", wintypes.UINT),
        ("statusFlags", wintypes.UINT),
    ]


class _DISPLAYCONFIG_PATH_TARGET_INFO(ctypes.Structure):
    _fields_ = [
        ("adapterId", _LUID),
        ("id", wintypes.UINT),
        ("modeInfoIdx", wintypes.UINT),
        ("outputTechnology", wintypes.UINT),
        ("rotation", wintypes.UINT),
        ("scaling", wintypes.UINT),
        ("refreshRate", _RATIONAL),
        ("scanLineOrdering", wintypes.UINT),
        ("targetAvailable", wintypes.BOOL),
        ("statusFlags", wintypes.UINT),
    ]


class _DISPLAYCONFIG_PATH_INFO(ctypes.Structure):
    _fields_ = [
        ("sourceInfo", _DISPLAYCONFIG_PATH_SOURCE_INFO),
        ("targetInfo", _DISPLAYCONFIG_PATH_TARGET_INFO),
        ("flags", wintypes.UINT),
    ]


class _DISPLAYCONFIG_DEVICE_INFO_HEADER(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.UINT),
        ("size", wintypes.UINT),
        ("adapterId", _LUID),
        ("id", wintypes.UINT),
    ]


class _DISPLAYCONFIG_TARGET_DEVICE_NAME(ctypes.Structure):
    _fields_ = [
        ("header", _DISPLAYCONFIG_DEVICE_INFO_HEADER),
        ("flags", wintypes.UINT),
        ("outputTechnology", wintypes.UINT),
        ("edidManufactureId", wintypes.USHORT),
        ("edidProductCodeId", wintypes.USHORT),
        ("connectorInstance", wintypes.UINT),
        ("monitorFriendlyDeviceName", wintypes.WCHAR * 64),
        ("monitorDevicePath", wintypes.WCHAR * 128),
    ]


_VDD_MARKERS = ("mtt", "vdd by", "virtual display", "virtual monitor", "mttvdd", "mtt1337")


def _set_prototypes(user32: Any) -> str | None:
    try:
        user32.QueryDisplayConfig.argtypes = [
            wintypes.UINT,
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(_DISPLAYCONFIG_PATH_INFO),
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(_DISPLAYCONFIG_MODE_INFO),
            ctypes.c_void_p,
        ]
        user32.QueryDisplayConfig.restype = wintypes.LONG
        user32.SetDisplayConfig.argtypes = [
            wintypes.UINT,
            ctypes.POINTER(_DISPLAYCONFIG_PATH_INFO),
            wintypes.UINT,
            ctypes.POINTER(_DISPLAYCONFIG_MODE_INFO),
            wintypes.UINT,
        ]
        user32.SetDisplayConfig.restype = wintypes.LONG
        user32.DisplayConfigGetDeviceInfo.argtypes = [ctypes.c_void_p]
        user32.DisplayConfigGetDeviceInfo.restype = wintypes.LONG
    except Exception as exc:
        return f"cannot configure DisplayConfig APIs: {exc}"
    return None


def _query_active_display_config(
    user32: Any,
) -> tuple[Any, Any, int, int, str | None]:
    last_error = "QueryDisplayConfig failed"
    for flags in (
        QDC_ONLY_ACTIVE_PATHS | QDC_VIRTUAL_MODE_AWARE,
        QDC_ONLY_ACTIVE_PATHS,
    ):
        path_capacity = 32
        mode_capacity = 64
        for _ in range(3):
            paths = (_DISPLAYCONFIG_PATH_INFO * path_capacity)()
            modes = (_DISPLAYCONFIG_MODE_INFO * mode_capacity)()
            path_count = wintypes.UINT(path_capacity)
            mode_count = wintypes.UINT(mode_capacity)
            ctypes.set_last_error(0)
            try:
                rc = int(
                    user32.QueryDisplayConfig(
                        flags,
                        ctypes.byref(path_count),
                        paths,
                        ctypes.byref(mode_count),
                        modes,
                        None,
                    )
                )
                err = ctypes.get_last_error()
            except Exception as exc:
                return None, None, 0, 0, f"QueryDisplayConfig error: {exc}"
            if rc == 0:
                return (
                    paths,
                    modes,
                    int(path_count.value),
                    int(mode_count.value),
                    None,
                )
            if rc == 122 and (
                int(path_count.value) > path_capacity
                or int(mode_count.value) > mode_capacity
            ):
                path_capacity = max(int(path_count.value), path_capacity * 2)
                mode_capacity = max(int(mode_count.value), mode_capacity * 2)
                continue
            last_error = (
                f"QueryDisplayConfig failed ({_error_description(rc)}, "
                f"os error {err}) with flags 0x{flags:x}"
            )
            break
    return None, None, 0, 0, last_error


def _mode_index(raw: int, path_flags: int) -> int | None:
    """Decode the mode-info index from a path's modeInfoIdx union member.

    With DISPLAYCONFIG_PATH_SUPPORT_VIRTUAL_MODE set (Windows 10+), the union
    carries cloneGroupId in the low 16 bits and the mode-info index in the
    high 16 bits.  Without that flag the value is a direct UINT32 index.
    """
    if int(path_flags) & DISPLAYCONFIG_PATH_SUPPORT_VIRTUAL_MODE:
        idx = (int(raw) >> 16) & 0xFFFF
        return None if idx == 0xFFFF else idx
    idx = int(raw)
    return None if idx == 0xFFFFFFFF else idx


def query_display_targets(user32: Any) -> list[dict[str, Any]]:
    """Enumerate active DisplayConfig paths together with target names.

    This works in both extended and Windows full-mirror (clone) modes: clone
    targets do not appear in GDI's monitor enumeration but are present here.
    Each returned dict contains source-mode geometry and the target's friendly
    name / device path.  The existing QDC paths are not modified.
    """
    setup_error = _set_prototypes(user32)
    if setup_error:
        return []
    paths, modes, path_count, mode_count, query_error = _query_active_display_config(user32)
    if query_error or paths is None or modes is None:
        return []
    targets: list[dict[str, Any]] = []
    for index in range(path_count):
        path = paths[index]
        src_index = _mode_index(int(path.sourceInfo.modeInfoIdx), int(path.flags))
        target_index = _mode_index(int(path.targetInfo.modeInfoIdx), int(path.flags))
        source_rect: dict[str, Any] = {}
        if src_index is not None and src_index < mode_count:
            src = modes[src_index]
            if int(src.infoType) == DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE:
                source_rect = {
                    "x": int(src.u.sourceMode.position.x),
                    "y": int(src.u.sourceMode.position.y),
                    "width": int(src.u.sourceMode.width),
                    "height": int(src.u.sourceMode.height),
                }
        name_info = _DISPLAYCONFIG_TARGET_DEVICE_NAME()
        name_info.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME
        name_info.header.size = ctypes.sizeof(name_info)
        name_info.header.adapterId = path.targetInfo.adapterId
        name_info.header.id = path.targetInfo.id
        friendly = ""
        device_path = ""
        try:
            rc = int(user32.DisplayConfigGetDeviceInfo(ctypes.byref(name_info)))
            if rc == 0:
                friendly = str(name_info.monitorFriendlyDeviceName)
                device_path = str(name_info.monitorDevicePath)
        except Exception:
            pass
        identity = f"{friendly} {device_path}".lower()
        targets.append(
            {
                "path_index": index,
                "is_vdd": any(marker in identity for marker in _VDD_MARKERS),
                "friendly_name": friendly,
                "monitor_device_path": device_path,
                "target_id": int(path.targetInfo.id),
                "target_adapter_low": int(path.targetInfo.adapterId.LowPart),
                "source_mode_index": src_index,
                "target_mode_index": target_index,
                "output_technology": int(path.targetInfo.outputTechnology),
                "path_flags": int(path.flags),
                "clone_group_id": int(path.sourceInfo.modeInfoIdx) & 0xFFFF,
                "source_x": source_rect.get("x"),
                "source_y": source_rect.get("y"),
                "source_width": source_rect.get("width"),
                "source_height": source_rect.get("height"),
            }
        )
    return targets


def apply_positions(
    user32: Any,
    monitors: list[dict[str, Any]],
    entries: list[dict[str, Any]],
) -> tuple[bool, str | None, list[str]]:
    """Apply source-mode positions for the supplied displays.

    ``monitors`` are the currently active GDI monitor descriptions (used to
    map a device name to its current DisplayConfig source mode); ``entries``
    are the desired layout entries ``{device, x, y, width?, height?}``.
    Positions are validated and then applied through a single
    ``SetDisplayConfig`` call.  Returns ``(ok, error, notes)``.
    """
    if not entries:
        return True, None, []
    setup_error = _set_prototypes(user32)
    if setup_error:
        return False, setup_error, []

    paths, modes, path_count, mode_count, query_error = _query_active_display_config(user32)
    if query_error:
        return False, query_error, []
    assert paths is not None and modes is not None

    current_by_device = {
        str(monitor.get("device")): monitor
        for monitor in monitors
        if monitor.get("device")
    }
    sources: list[dict[str, Any]] = []
    for index in range(path_count):
        path = paths[index]
        src_index = _mode_index(int(path.sourceInfo.modeInfoIdx), int(path.flags))
        if src_index is None or src_index >= mode_count:
            return False, f"display topology: invalid source mode index for path {index}", []
        mode = modes[src_index]
        if int(mode.infoType) != DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE:
            return False, f"display topology: path {index} points to non-source mode {src_index}", []
        source = mode.u.sourceMode
        sources.append(
            {
                "path": index,
                "mode_index": src_index,
                "x": int(source.position.x),
                "y": int(source.position.y),
                "width": int(source.width),
                "height": int(source.height),
            }
        )

    apply_changes: list[tuple[int, int, int]] = []
    for entry in entries:
        device = str(entry.get("device") or "")
        if not device:
            return False, "display topology: entry is missing a device", []
        monitor = current_by_device.get(device)
        if monitor is None:
            return False, f"display topology: active monitor {device} was not found", []
        cur_x = int(monitor.get("x", 0))
        cur_y = int(monitor.get("y", 0))
        matches = [
            source
            for source in sources
            if source["x"] == cur_x and source["y"] == cur_y
        ]
        if len(matches) > 1:
            matches = [
                source
                for source in matches
                if source["width"] == int(monitor.get("width", 0))
                and source["height"] == int(monitor.get("height", 0))
            ]
        if not matches:
            return (
                False,
                f"display topology: no DisplayConfig source path matches {device} at ({cur_x}, {cur_y})",
                [],
            )
        if len(matches) > 1:
            return False, f"display topology: ambiguous DisplayConfig source path for {device}", []
        source = matches[0]
        requested_width = entry.get("width")
        requested_height = entry.get("height")
        if (
            requested_width
            and requested_height
            and (
                int(requested_width) != source["width"]
                or int(requested_height) != source["height"]
            )
        ):
            return (
                False,
                f"display topology: resolution change for {device} "
                f"({source['width']}x{source['height']} -> "
                f"{requested_width}x{requested_height}) is not supported by this helper",
                [],
            )
        apply_changes.append(
            (
                int(source["mode_index"]),
                int(entry.get("x", 0)),
                int(entry.get("y", 0)),
            )
        )

    primary_entries = [entry for entry in entries if entry.get("primary")]
    if primary_entries and any(
        int(entry.get("x", 0)) != 0 or int(entry.get("y", 0)) != 0
        for entry in primary_entries
    ):
        return False, "display topology: the primary display must be placed at (0, 0)", []

    for mode_index, x, y in apply_changes:
        modes[mode_index].u.sourceMode.position.x = x
        modes[mode_index].u.sourceMode.position.y = y

    supports_virtual_mode = any(
        int(paths[index].flags) & DISPLAYCONFIG_PATH_SUPPORT_VIRTUAL_MODE
        for index in range(path_count)
    )
    base_flags = SDC_USE_SUPPLIED_DISPLAY_CONFIG
    if supports_virtual_mode:
        base_flags |= SDC_VIRTUAL_MODE_AWARE
    validate_flags = base_flags | SDC_VALIDATE
    ctypes.set_last_error(0)
    try:
        rc = int(
            user32.SetDisplayConfig(
                path_count, paths, mode_count, modes, validate_flags
            )
        )
        err = ctypes.get_last_error()
    except Exception as exc:
        return False, f"SetDisplayConfig validation error: {exc}", []
    if rc != 0:
        return (
            False,
            f"SetDisplayConfig validation failed ({_error_description(rc)}, os error {err})",
            [],
        )

    apply_flags = base_flags | SDC_APPLY
    ctypes.set_last_error(0)
    try:
        rc = int(
            user32.SetDisplayConfig(path_count, paths, mode_count, modes, apply_flags)
        )
        err = ctypes.get_last_error()
    except Exception as exc:
        return False, f"SetDisplayConfig apply error: {exc}", []
    if rc != 0:
        return (
            False,
            f"SetDisplayConfig apply failed ({_error_description(rc)}, os error {err})",
            [],
        )
    return True, None, []


__all__ = ["apply_positions", "query_display_targets"]
