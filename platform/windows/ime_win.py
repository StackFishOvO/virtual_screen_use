"""Windows IME / keyboard layout adapter using Win32 user32 + imm32.

Switching is performed with WM_INPUTLANGCHANGEREQUEST to the foreground window
(or ActivateKeyboardLayout when there is no foreground window).  Wubi is only
reported as available when an installed layout description identifies a Wubi
IME; on machines without Wubi the call fails honestly and the kernel falls
back to Unicode injection in ``ime="auto"`` mode.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
import threading
import time
from typing import Any

WM_INPUTLANGCHANGEREQUEST = 0x0050
KLF_ACTIVATE = 0x00000001
KLF_SETFORPROCESS = 0x00000100

_LANG_NAMES = {
    0x0409: "English (United States)",
    0x0809: "English (United Kingdom)",
    0x1009: "English (Canada)",
    0x0C09: "English (Australia)",
    0x1409: "English (New Zealand)",
    0x0804: "Chinese (Simplified)",
    0x0404: "Chinese (Traditional)",
    0x0411: "Japanese",
    0x0412: "Korean",
    0x0407: "German",
    0x040C: "French",
    0x0C0A: "Spanish",
}
_ENGLISH_LANGS = {0x0409, 0x0809, 0x1009, 0x0C09, 0x1409, 0x1809, 0x1C09, 0x2009, 0x2409, 0x2809, 0x2C09, 0x3009, 0x3409}


def _is_real_dll(obj: Any) -> bool:
    try:
        return isinstance(obj, ctypes.CDLL)
    except Exception:
        return False


def _layout_id(hkl: int) -> str:
    return f"0x{int(hkl) & 0xFFFFFFFF:08X}"


class WindowsIMEAdapter:
    """Inspect installed keyboard layouts / IMEs and switch the active one."""

    def __init__(
        self,
        user32: Any = None,
        imm32: Any = None,
        layouts: list[dict[str, Any]] | None = None,
        *,
        current_source_id: str | None = None,
    ) -> None:
        if user32 is not None:
            self._user32 = user32
        elif sys.platform == "win32":
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        else:
            self._user32 = None

        if imm32 is not None:
            self._imm32 = imm32
        elif sys.platform == "win32":
            try:
                self._imm32 = ctypes.WinDLL("imm32", use_last_error=True)
            except Exception:
                self._imm32 = None
        else:
            self._imm32 = None

        self._real_user32 = _is_real_dll(self._user32)
        self._layouts_override: list[dict[str, Any]] | None = None
        self._current_override: str | None = None
        if layouts is not None:
            self._layouts_override = []
            for item in layouts:
                copied = dict(item)
                copied.setdefault("id", "")
                copied.setdefault("description", "")
                copied.setdefault("language_id", 0)
                copied["is_wubi"] = bool(copied.get("is_wubi")) or any(
                    token in str(copied.get("description", "")).lower() for token in ("wubi", "五笔", "五筆")
                )
                self._layouts_override.append(copied)
            self._current_override = current_source_id or (
                next((str(x["id"]) for x in self._layouts_override if not x["is_wubi"] and self._is_english_lang(int(x.get("language_id", 0)))), None)
                or (str(self._layouts_override[0]["id"]) if self._layouts_override else None)
            )
        elif current_source_id is not None:
            self._current_override = current_source_id

        if self._real_user32:
            self._setup_prototypes()
        self._lock = threading.RLock()

    def _setup_prototypes(self) -> None:
        u = self._user32
        try:
            u.GetKeyboardLayoutList.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
            u.GetKeyboardLayoutList.restype = ctypes.c_int
            u.GetKeyboardLayout.argtypes = [wintypes.DWORD]
            u.GetKeyboardLayout.restype = ctypes.c_void_p
            u.GetForegroundWindow.argtypes = []
            u.GetForegroundWindow.restype = ctypes.c_void_p
            u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
            u.GetWindowThreadProcessId.restype = wintypes.DWORD
            u.PostMessageW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            u.PostMessageW.restype = wintypes.BOOL
            u.ActivateKeyboardLayout.argtypes = [ctypes.c_void_p, wintypes.UINT]
            u.ActivateKeyboardLayout.restype = ctypes.c_void_p
            u.LoadKeyboardLayoutW.argtypes = [wintypes.LPCWSTR, wintypes.UINT]
            u.LoadKeyboardLayoutW.restype = ctypes.c_void_p
        except Exception:
            pass
        if self._imm32 is not None:
            try:
                self._imm32.ImmGetDescriptionW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR, wintypes.UINT]
                self._imm32.ImmGetDescriptionW.restype = wintypes.UINT
            except Exception:
                pass

    @staticmethod
    def _is_english_lang(lang_id: int) -> bool:
        return int(lang_id) in _ENGLISH_LANGS

    def _describe(self, hkl: int) -> str:
        description = ""
        if self._imm32 is not None and self._real_user32:
            try:
                buf = ctypes.create_unicode_buffer(256)
                length = int(self._imm32.ImmGetDescriptionW(ctypes.c_void_p(int(hkl)), buf, 256))
                if length > 0:
                    description = buf.value
            except Exception:
                description = ""
        if description:
            return description
        lang_id = int(hkl) & 0xFFFF
        return _LANG_NAMES.get(lang_id, f"Keyboard layout {_layout_id(hkl)}")

    def _layouts(self) -> list[dict[str, Any]]:
        if self._layouts_override is not None:
            return [dict(x) for x in self._layouts_override]
        if self._user32 is None:
            return []
        layouts: list[dict[str, Any]] = []
        if not self._real_user32:
            return layouts
        try:
            count = int(self._user32.GetKeyboardLayoutList(0, None))
            if count <= 0:
                return []
            arr = (ctypes.c_void_p * count)()
            count = int(self._user32.GetKeyboardLayoutList(count, arr))
            for idx in range(min(count, len(arr))):
                hkl = int(arr[idx] or 0)
                if not hkl:
                    continue
                description = self._describe(hkl)
                lang_id = hkl & 0xFFFF
                lowered = description.lower()
                is_wubi = any(token in lowered for token in ("wubi", "五笔", "五筆"))
                layouts.append(
                    {
                        "id": _layout_id(hkl),
                        "hkl": hkl,
                        "description": description,
                        "language_id": lang_id,
                        "language": _LANG_NAMES.get(lang_id, _layout_id(hkl)),
                        "is_wubi": is_wubi,
                    }
                )
        except Exception:
            return layouts
        # De-duplicate while preserving order.
        seen: set[str] = set()
        unique: list[dict[str, Any]] = []
        for item in layouts:
            if item["id"] not in seen:
                seen.add(item["id"])
                unique.append(item)
        return unique

    def _current_hkl(self) -> int | None:
        if self._layouts_override is not None:
            if self._current_override is None:
                return None
            try:
                return int(self._current_override, 16)
            except (TypeError, ValueError):
                return None
        if not self._real_user32:
            return None
        try:
            hwnd = self._user32.GetForegroundWindow()
            if hwnd:
                tid = int(self._user32.GetWindowThreadProcessId(hwnd, None))
                hkl = self._user32.GetKeyboardLayout(tid)
            else:
                hkl = self._user32.GetKeyboardLayout(0)
            return int(hkl) if hkl else None
        except Exception:
            return None

    def _pick_wubi(self, layouts: list[dict[str, Any]]) -> dict[str, Any] | None:
        return next((item for item in layouts if item.get("is_wubi")), None)

    def _pick_english(self, layouts: list[dict[str, Any]], current_hkl: int | None = None) -> dict[str, Any] | None:
        for item in layouts:
            if self._is_english_lang(int(item.get("language_id", 0))):
                return item
        for item in layouts:
            lowered = str(item.get("description", "")).lower()
            if not item.get("is_wubi") and any(token in lowered for token in ("english", "abc", "us keyboard", "en-us", "en-gb")):
                return item
        # A non-IME Chinese keyboard such as "Chinese (Simplified) - US Keyboard"
        # is safe for ASCII injection; use the current layout when nothing better.
        if current_hkl:
            for item in layouts:
                if int(item.get("hkl", -1)) == current_hkl and not item.get("is_wubi"):
                    return item
        for item in layouts:
            if not item.get("is_wubi"):
                return item
        return None

    def status(self) -> dict[str, Any]:
        with self._lock:
            layouts = self._layouts()
            if self._user32 is None:
                return {
                    "ok": False,
                    "status": "unsupported",
                    "error": "user32 unavailable",
                    "current": "unknown",
                    "current_source_id": None,
                    "wubi_source_id": None,
                    "wubi_available": False,
                    "english_source_id": None,
                    "layouts": layouts,
                }
            wubi = self._pick_wubi(layouts)
            current_hkl = self._current_hkl()
            # A layout just switched to may not yet be visible to the next status
            # call; fall back to the override when needed.
            if self._layouts_override is not None and current_hkl is None and self._current_override:
                current_hkl = int(self._current_override, 16)
            current_item = next(
                (item for item in layouts if current_hkl and int(item.get("hkl", -1)) == current_hkl),
                None,
            )
            if current_item is None and current_hkl:
                desc = self._describe(current_hkl)
                current_item = {
                    "id": _layout_id(current_hkl),
                    "hkl": current_hkl,
                    "description": desc,
                    "language_id": current_hkl & 0xFFFF,
                    "language": _LANG_NAMES.get(current_hkl & 0xFFFF, _layout_id(current_hkl)),
                    "is_wubi": any(token in desc.lower() for token in ("wubi", "五笔", "五筆")),
                }
                layouts.append(current_item)
            english = self._pick_english(layouts, current_hkl)
            if current_item is not None and current_item.get("is_wubi"):
                current = "wubi"
            else:
                current = "english"
            current_id = _layout_id(current_hkl) if current_hkl else (self._current_override if self._layouts_override is not None else None)
            return {
                "ok": True,
                "status": "ok",
                "current": current,
                "current_source_id": current_id,
                "current_layout": current_item,
                "wubi_available": wubi is not None,
                "wubi_source_id": wubi["id"] if wubi else None,
                "english_source_id": english["id"] if english else None,
                "layouts": layouts,
                "method": "win32_keyboard_layout" if self._layouts_override is None else "synthetic",
            }

    def _find_layout(self, layouts: list[dict[str, Any]], target: str) -> dict[str, Any] | None:
        wanted = target.strip().lower()
        for item in layouts:
            if str(item.get("id", "")).lower() == wanted:
                return item
        return None

    def _activate(self, target_item: dict[str, Any]) -> tuple[bool, str | None]:
        target_id = str(target_item.get("id", ""))
        hkl = int(target_item.get("hkl", int(target_id, 16) if target_id else 0))
        if self._layouts_override is not None:
            self._current_override = target_id
            return True, None
        if not self._real_user32:
            return False, "user32 unavailable"
        try:
            hwnd = self._user32.GetForegroundWindow()
        except Exception:
            hwnd = None
        if hwnd:
            try:
                ok = bool(self._user32.PostMessageW(hwnd, WM_INPUTLANGCHANGEREQUEST, 0, hkl))
                if ok:
                    time.sleep(0.03)
                    return True, None
            except Exception as exc:
                return False, str(exc)
        try:
            loaded = int(self._user32.ActivateKeyboardLayout(ctypes.c_void_p(hkl), KLF_ACTIVATE) or 0)
            if loaded:
                return True, None
            loaded = int(self._user32.LoadKeyboardLayoutW(target_id, KLF_ACTIVATE) or 0)
            if loaded:
                return True, None
        except Exception as exc:
            return False, str(exc)
        return False, f"failed to activate keyboard layout {target_id}"

    def switch(self, target: str) -> dict[str, Any]:
        """Switch to ``wubi``, ``english`` or an explicit layout id like ``0x...``."""
        with self._lock:
            normalized = str(target).strip()
            lowered = normalized.lower()
            layouts = self._layouts()
            status = self.status()
            current_id = status.get("current_source_id")
            if self._user32 is None:
                return {
                    "ok": False,
                    "status": "unsupported",
                    "error": "user32 unavailable",
                    "current": "unknown",
                    "current_source_id": None,
                }
            if lowered == "wubi":
                target_item = self._pick_wubi(layouts)
                if target_item is None:
                    return {
                        "ok": False,
                        "status": "unavailable",
                        "error": "Wubi keyboard layout/IME is not installed or not detected",
                        "current": status.get("current", "english"),
                        "current_source_id": current_id,
                        "previous_source_id": current_id,
                        "wubi_available": False,
                        "wubi_source_id": None,
                        "layouts": layouts,
                    }
            elif lowered.startswith("0x"):
                target_item = self._find_layout(layouts, normalized)
                if target_item is None:
                    return {
                        "ok": False,
                        "status": "unavailable",
                        "error": f"keyboard layout {normalized} is not installed",
                        "current": status.get("current", "english"),
                        "current_source_id": current_id,
                        "previous_source_id": current_id,
                        "layouts": layouts,
                    }
            else:
                english_targets = {
                    "english",
                    "en",
                    "en-us",
                    "en_us",
                    "com.apple.keylayout.abc",
                    "com.apple.keylayout.us",
                    "com.apple.inputmethod.abc",
                }
                if lowered not in english_targets:
                    return {
                        "ok": False,
                        "status": "unavailable",
                        "error": f"unknown IME target {normalized!r}; use 'wubi', 'english' or a 0x layout id",
                        "current": status.get("current", "english"),
                        "current_source_id": current_id,
                        "previous_source_id": current_id,
                        "layouts": layouts,
                    }
                # "english" and Apple source ids used by the kernel's default
                # restore target are all treated as the English layout request.
                target_item = self._pick_english(layouts, int(current_id, 16) if current_id and current_id.startswith("0x") else None)
                if target_item is None:
                    # No layouts at all (or only Wubi): a no-op success is honest
                    # when we are already not on Wubi.
                    if status.get("current") != "wubi":
                        return {
                            "ok": True,
                            "status": "ok",
                            "current": "english",
                            "current_source_id": current_id,
                            "previous_source_id": current_id,
                            "switched": False,
                            "note": "no English keyboard layout detected; current source left unchanged",
                            "layouts": layouts,
                        }
                    return {
                        "ok": False,
                        "status": "unavailable",
                        "error": "English keyboard layout is not installed or not detected",
                        "current": status.get("current", "english"),
                        "current_source_id": current_id,
                        "previous_source_id": current_id,
                        "layouts": layouts,
                    }
            target_id = str(target_item.get("id", ""))
            if current_id and target_id.lower() == str(current_id).lower():
                return {
                    "ok": True,
                    "status": "ok",
                    "current": "wubi" if target_item.get("is_wubi") else "english",
                    "current_source_id": target_id,
                    "previous_source_id": current_id,
                    "switched": False,
                    "wubi_available": self._pick_wubi(layouts) is not None,
                    "wubi_source_id": (self._pick_wubi(layouts) or {}).get("id"),
                    "layouts": layouts,
                }
            ok, err = self._activate(target_item)
            if not ok:
                return {
                    "ok": False,
                    "status": "error",
                    "error": err or "keyboard layout switch failed",
                    "current": status.get("current", "english"),
                    "current_source_id": current_id,
                    "previous_source_id": current_id,
                    "target_source_id": target_id,
                    "layouts": layouts,
                }
            wubi = self._pick_wubi(layouts)
            return {
                "ok": True,
                "status": "ok",
                "current": "wubi" if target_item.get("is_wubi") else "english",
                "current_source_id": target_id,
                "previous_source_id": current_id,
                "switched": True,
                "wubi_available": wubi is not None,
                "wubi_source_id": wubi["id"] if wubi else None,
                "hotkey": None,
                "layouts": layouts,
            }
