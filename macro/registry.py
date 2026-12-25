"""Macro registry and expander interface."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class MacroStep:
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    delay_ms: int = 0


@dataclass
class FunctionCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    delay_ms: int = 0


_MACROS: dict[str, list[MacroStep]] = {}


def register_macro(name: str, steps: list[MacroStep]) -> None:
    """Register a named macro definition."""
    _MACROS[name] = list(steps)


def expand_macro(name: str) -> list[FunctionCall]:
    """Expand a registered macro into FunctionCall sequence.

    The current scope defines the schema and interface stub.
    Returns an empty list when the macro is not registered.
    """
    steps = _MACROS.get(name, [])
    return [FunctionCall(name=s.action, args=dict(s.params), delay_ms=s.delay_ms) for s in steps]


def list_macros() -> list[str]:
    return sorted(_MACROS.keys())
