"""Pluggable Windows input backend interface and factory.

All Windows input backends implement the same ``InputBackend`` protocol so the
rest of ``virtual_screen_use`` (``PlatformBridge``, ``AgentKernel``, MCP, CLI,
and SDKs) can switch between ``sendinput`` (default, zero-dependency) and
user-enabled driver-level backends (such as ``interception``) without touching
upper-layer code.

Stealth/driver backends are NEVER enabled automatically: the user must install
the supported driver package themselves and explicitly select it in config.
"""

from __future__ import annotations

from typing import Any, Callable, Protocol, runtime_checkable


@runtime_checkable
class InputBackend(Protocol):
    """Standard interface for Windows mouse/keyboard injection and hooks."""

    backend_name: str

    def probe(self) -> dict[str, Any]: ...

    def mouse_position(self) -> dict[str, Any]: ...

    def mouse_move(self, x: int, y: int) -> dict[str, Any]: ...

    def mouse_move_path(
        self,
        points: list[Any],
        *,
        drag: bool = False,
    ) -> dict[str, Any]: ...

    def mouse_wheel(self, delta_y: int, delta_x: int = 0) -> dict[str, Any]: ...

    def mouse_click(
        self,
        x: int,
        y: int,
        button: str = "left",
        *,
        restore_cursor: bool = False,
    ) -> dict[str, Any]: ...

    def key_press(self, scan_code: int, down: bool = True) -> dict[str, Any]: ...

    def type_text(self, text: str) -> dict[str, Any]: ...

    def type_ascii(self, text: str, delay_ms: float | None = None) -> dict[str, Any]: ...

    def key_combo(self, keys: list[str]) -> dict[str, Any]: ...

    def check_target_pid(self, target_pid: int | None) -> dict[str, Any] | None: ...

    def intercept_on(
        self,
        mode: str = "both",
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_exit: Callable[[int | None], None] | None = None,
        hotkey_spec: str | None = None,
        hotkey_code: int = 51,
        hotkey_shift: bool = True,
    ) -> dict[str, Any]: ...

    def intercept_off(self) -> dict[str, Any]: ...

    def intercept_status(self) -> dict[str, Any]: ...


def create_windows_input_adapter(
    backend: str = "sendinput",
    *,
    dll_path: str = "",
    allow_fallback: bool = False,
) -> InputBackend:
    """Create the requested Windows input backend.

    - ``"sendinput"`` (default): built-in Win32 ``SendInput`` + low-level hooks.
    - ``"interception"`` / ``"stealth"``: Interception-protocol driver backend
      (compatible with ``oblita/Interception`` and ``OpenInputBridge``).
      If unavailable and ``allow_fallback=False`` (default), returns the
      backend instance in an unavailable state so callers get an honest error
      instead of silently pretending stealth mode is active.
    """
    normalized = str(backend or "sendinput").strip().lower()
    if normalized in ("", "sendinput", "default"):
        from .input_win import WindowsInputAdapter

        return WindowsInputAdapter()

    if normalized in ("interception", "stealth"):
        from .interception_win import InterceptionInputAdapter

        adapter = InterceptionInputAdapter(
            dll_path=dll_path,
            allow_unicode_fallback=allow_fallback,
        )
        if allow_fallback:
            status = adapter.probe()
            if not status.get("ok"):
                from .input_win import WindowsInputAdapter

                return WindowsInputAdapter()
        return adapter

    raise ValueError(f"unsupported Windows input backend: {backend!r}")
