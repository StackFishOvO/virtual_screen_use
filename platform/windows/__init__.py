"""Windows platform adapters for virtual_screen_use."""

from .display_win import WindowsDisplayAdapter
from .dxgi_capture import DxgiCapture
from .hotkey_win import WindowsHotkeyAdapter, parse_win_hotkey
from .ime_win import WindowsIMEAdapter
from .input_backend import InputBackend, create_windows_input_adapter
from .input_win import WindowsInputAdapter
from .interception_win import InterceptionInputAdapter
from .window_win import foreground_window_info

__all__ = [
    "DxgiCapture",
    "InputBackend",
    "InterceptionInputAdapter",
    "WindowsDisplayAdapter",
    "WindowsHotkeyAdapter",
    "WindowsIMEAdapter",
    "WindowsInputAdapter",
    "create_windows_input_adapter",
    "foreground_window_info",
    "parse_win_hotkey",
]
