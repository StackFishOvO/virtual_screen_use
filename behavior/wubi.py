"""Wubi86 text segmentation, mapping table, and override registry."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import random
from typing import Literal

from .kinematics import DEFAULT_KINEMATICS, Kinematics

SegmentKind = Literal["chinese", "english"]
_DEFAULT_MAP_PATH = Path(__file__).resolve().parent / "wubi_map.json"
_RUNTIME_OVERRIDES: dict[str, tuple[str, str]] = {}


def register_wubi_override(char: str, code: str, selection_key: str = " ") -> None:
    """Register or override a character → Wubi code (+ selection key) mapping at runtime."""
    if len(char) != 1:
        raise ValueError("char must be a single character")
    _RUNTIME_OVERRIDES[char] = (code.lower(), selection_key)


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return 0x4E00 <= code <= 0x9FFF


def segment_text(text: str) -> list[tuple[SegmentKind, str]]:
    """Split mixed Chinese/English text into contiguous segments."""
    if not text:
        return []
    segments: list[tuple[SegmentKind, str]] = []
    cur_kind: SegmentKind = "chinese" if _is_cjk(text[0]) else "english"
    buf: list[str] = [text[0]]
    for ch in text[1:]:
        kind: SegmentKind = "chinese" if _is_cjk(ch) else "english"
        if kind == cur_kind:
            buf.append(ch)
        else:
            segments.append((cur_kind, "".join(buf)))
            cur_kind = kind
            buf = [ch]
    segments.append((cur_kind, "".join(buf)))
    return segments


@dataclass
class KeyStep:
    """Single logical key injection step produced by the Wubi encoder."""

    mode: Literal["wubi", "english", "unicode_fallback"]
    char: str
    keys: str
    delay_ms: float


class WubiEncoder:
    """Encodes mixed text into Wubi/English key sequences with human-like timing."""

    def __init__(self, map_path: str | Path | None = None) -> None:
        path = Path(map_path) if map_path else _DEFAULT_MAP_PATH
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.table: dict[str, tuple[str, str]] = {}
        for ch, val in raw.items():
            if isinstance(val, str):
                self.table[ch] = (val, " ")
            elif isinstance(val, dict):
                self.table[ch] = (str(val["code"]), str(val.get("select", " ")))

    def lookup(self, char: str) -> tuple[str, str] | None:
        if char in _RUNTIME_OVERRIDES:
            return _RUNTIME_OVERRIDES[char]
        return self.table.get(char)

    def encode_segments(
        self,
        text: str,
        kinematics: Kinematics | None = None,
        seed: int | None = None,
    ) -> list[tuple[SegmentKind, list[KeyStep]]]:
        k = kinematics or DEFAULT_KINEMATICS
        rng = random.Random(seed)
        burst_target = max(1, int(round(rng.gauss(k.word_burst_mean, max(0.2, k.word_burst_std)))))
        burst_pos = 0

        def sample_delay() -> float:
            nonlocal burst_pos, burst_target
            base = max(25.0, rng.gauss(k.inter_key_interval_mean_ms, max(5.0, k.inter_key_interval_std_ms)))
            burst_pos += 1
            if burst_pos >= burst_target:
                burst_pos = 0
                burst_target = max(1, int(round(rng.gauss(k.word_burst_mean, max(0.2, k.word_burst_std)))))
                base *= 1.35
            return round(base, 2)

        output: list[tuple[SegmentKind, list[KeyStep]]] = []
        for kind, seg in segment_text(text):
            steps: list[KeyStep] = []
            if kind == "english":
                for ch in seg:
                    steps.append(KeyStep(mode="english", char=ch, keys=ch, delay_ms=sample_delay()))
            else:
                for ch in seg:
                    entry = self.lookup(ch)
                    if entry is not None:
                        code, sel = entry
                        steps.append(KeyStep(mode="wubi", char=ch, keys=code + sel, delay_ms=sample_delay()))
                    else:
                        steps.append(KeyStep(mode="unicode_fallback", char=ch, keys=ch, delay_ms=sample_delay()))
            output.append((kind, steps))
        return output


def humanize_typing_plan(
    text: str,
    *,
    base_interval_ms: float = 80.0,
    jitter_ratio: float = 0.2,
    typo_rate: float = 0.02,
    seed: int | None = None,
) -> list[tuple[str, float, bool]]:
    """Build a human-like typing plan with mild speed jitter and occasional self-corrected typos.

    Returns a list of ``(char, delay_ms, is_typo_step)`` tuples.
    """
    import random

    rng = random.Random(seed)
    jitter = max(0.0, min(0.5, float(jitter_ratio)))
    rate = max(0.0, min(0.15, float(typo_rate)))
    nearby = "asdfghjklqwertyuiopzxcvbnm"
    plan: list[tuple[str, float, bool]] = []
    for ch in text:
        delay = max(10.0, base_interval_ms * (1.0 + rng.uniform(-jitter, jitter)))
        if rate > 0 and ch.isascii() and ch.isalpha() and rng.random() < rate:
            wrong = rng.choice([c for c in nearby if c != ch.lower()] or ["e"])
            plan.append((wrong, delay, True))
            plan.append(("\b", max(40.0, base_interval_ms * 1.1), True))
        plan.append((ch, delay, False))
    return plan
