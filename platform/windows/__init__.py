"""Windows platform adapters for virtual_screen_use."""

from .display_win import WindowsDisplayAdapter
from .dxgi_capture import DxgiCapture
from .hotkey_win import WindowsHotkeyAdapter, parse_win_hotkey
from .ime_win import WindowsIMEAdapter
from .input_win import WindowsInputAdapter
from .window_win import foreground_window_info

__all__ = [
    "DxgiCapture",
    "WindowsDisplayAdapter",
    "WindowsHotkeyAdapter",
    "WindowsIMEAdapter",
    "WindowsInputAdapter",
    "foreground_window_info",
    "parse_win_hotkey",
]
