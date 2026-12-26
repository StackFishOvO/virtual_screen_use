"""Windows platform adapters for virtual_screen_use."""

from .display_win import WindowsDisplayAdapter
from .hotkey_win import WindowsHotkeyAdapter, parse_win_hotkey
from .ime_win import WindowsIMEAdapter
from .input_win import WindowsInputAdapter

__all__ = [
    "WindowsDisplayAdapter",
    "WindowsHotkeyAdapter",
    "WindowsIMEAdapter",
    "WindowsInputAdapter",
    "parse_win_hotkey",
]
