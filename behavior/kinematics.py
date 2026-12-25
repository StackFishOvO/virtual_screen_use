"""Dual-buffer kinematics recording and aggregated statistics schema.

Raw trajectory coordinates stay strictly in memory (rolling ring buffers of 30 items)
and are never written to disk unless the user explicitly exports aggregated statistics.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, asdict
import json
import math
from pathlib import Path
from typing import Any, Literal

RecordingMode = Literal["event", "time"]

DEFAULT_KINEMATICS_DICT: dict[str, Any] = {
    "version": 1,
    "mouse": {
        "speed_mean": 450.0,
        "speed_std": 120.0,
        "accel_profile": "ease_out_cubic",
        "bezier_deviation_mean": 0.18,
        "bezier_deviation_std": 0.06,
        "hover_before_click_ms": {"mean": 85.0, "std": 30.0},
        "micro_jitter_px": 0.5,
    },
    "keyboard": {
        "inter_key_interval_ms": {"mean": 120.0, "std": 45.0},
        "word_burst_length": {"mean": 4.0, "std": 1.5},
        "backspace_rate": 0.03,
    },
}


@dataclass
class Kinematics:
    """Aggregated motion statistics containing no raw trajectory coordinates."""

    version: int = 1
    speed_mean: float = 450.0
    speed_std: float = 120.0
    accel_profile: str = "ease_out_cubic"
    bezier_deviation_mean: float = 0.18
    bezier_deviation_std: float = 0.06
    hover_before_click_mean_ms: float = 85.0
    hover_before_click_std_ms: float = 30.0
    micro_jitter_px: float = 0.5
    inter_key_interval_mean_ms: float = 120.0
    inter_key_interval_std_ms: float = 45.0
    word_burst_mean: float = 4.0
    word_burst_std: float = 1.5
    backspace_rate: float = 0.03

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "mouse": {
                "speed_mean": round(self.speed_mean, 3),
                "speed_std": round(self.speed_std, 3),
                "accel_profile": self.accel_profile,
                "bezier_deviation_mean": round(self.bezier_deviation_mean, 4),
                "bezier_deviation_std": round(self.bezier_deviation_std, 4),
                "hover_before_click_ms": {
                    "mean": round(self.hover_before_click_mean_ms, 2),
                    "std": round(self.hover_before_click_std_ms, 2),
                },
                "micro_jitter_px": round(self.micro_jitter_px, 3),
            },
            "keyboard": {
                "inter_key_interval_ms": {
                    "mean": round(self.inter_key_interval_mean_ms, 2),
                    "std": round(self.inter_key_interval_std_ms, 2),
                },
                "word_burst_length": {
                    "mean": round(self.word_burst_mean, 2),
                    "std": round(self.word_burst_std, 2),
                },
                "backspace_rate": round(self.backspace_rate, 4),
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Kinematics":
        mouse = data.get("mouse", {})
        kbd = data.get("keyboard", {})
        hover = mouse.get("hover_before_click_ms", {})
        iki = kbd.get("inter_key_interval_ms", {})
        burst = kbd.get("word_burst_length", {})
        return cls(
            version=int(data.get("version", 1)),
            speed_mean=float(mouse.get("speed_mean", 450.0)),
            speed_std=float(mouse.get("speed_std", 120.0)),
            accel_profile=str(mouse.get("accel_profile", "ease_out_cubic")),
            bezier_deviation_mean=float(mouse.get("bezier_deviation_mean", 0.18)),
            bezier_deviation_std=float(mouse.get("bezier_deviation_std", 0.06)),
            hover_before_click_mean_ms=float(hover.get("mean", 85.0)),
            hover_before_click_std_ms=float(hover.get("std", 30.0)),
            micro_jitter_px=float(mouse.get("micro_jitter_px", 0.5)),
            inter_key_interval_mean_ms=float(iki.get("mean", 120.0)),
            inter_key_interval_std_ms=float(iki.get("std", 45.0)),
            word_burst_mean=float(burst.get("mean", 4.0)),
            word_burst_std=float(burst.get("std", 1.5)),
            backspace_rate=float(kbd.get("backspace_rate", 0.03)),
        )


DEFAULT_KINEMATICS = Kinematics()


@dataclass
class InputSample:
    timestamp_ms: float
    kind: str  # "mouse_move" | "mouse_click" | "key_down" | "key_up"
    x: float = 0.0
    y: float = 0.0
    code: int = 0


def _mean_std(values: list[float], default_mean: float, default_std: float) -> tuple[float, float]:
    if not values:
        return default_mean, default_std
    mean = sum(values) / len(values)
    if len(values) < 2:
        return mean, default_std
    var = sum((v - mean) ** 2 for v in values) / len(values)
    return mean, math.sqrt(var)


@dataclass
class KinematicsRecorder:
    """Maintains dual 30-item ring buffers (event & time) plus online statistics."""

    buffer_size: int = 30
    time_sample_interval_ms: float = 33.0
    recording_mode: RecordingMode = "event"
    event_buffer: deque[InputSample] = field(init=False)
    time_buffer: deque[InputSample] = field(init=False)
    _speeds: list[float] = field(default_factory=list, init=False)
    _key_intervals: list[float] = field(default_factory=list, init=False)
    _last_move: InputSample | None = field(default=None, init=False)
    _last_key_ts: float | None = field(default=None, init=False)
    _last_time_sample_ts: float | None = field(default=None, init=False)
    _key_total: int = field(default=0, init=False)
    _backspace_count: int = field(default=0, init=False)
    _stats: Kinematics = field(default_factory=lambda: Kinematics())

    def __post_init__(self) -> None:
        self.event_buffer = deque(maxlen=self.buffer_size)
        self.time_buffer = deque(maxlen=self.buffer_size)

    def set_mode(self, mode: RecordingMode) -> None:
        if mode not in ("event", "time"):
            raise ValueError(f"Unsupported recording_mode: {mode}")
        self.recording_mode = mode

    def active_buffer(self) -> list[dict[str, Any]]:
        buf = self.event_buffer if self.recording_mode == "event" else self.time_buffer
        return [asdict(item) for item in buf]

    def record(self, sample: InputSample) -> None:
        # Both buffers are always maintained simultaneously.
        self.event_buffer.append(sample)
        if (
            self._last_time_sample_ts is None
            or (sample.timestamp_ms - self._last_time_sample_ts) >= self.time_sample_interval_ms
        ):
            self.time_buffer.append(sample)
            self._last_time_sample_ts = sample.timestamp_ms

        if sample.kind == "mouse_move":
            if self._last_move is not None:
                dt_s = (sample.timestamp_ms - self._last_move.timestamp_ms) / 1000.0
                if dt_s > 0.001:
                    dist = math.hypot(sample.x - self._last_move.x, sample.y - self._last_move.y)
                    self._speeds.append(dist / dt_s)
            self._last_move = sample
        elif sample.kind == "key_down":
            self._key_total += 1
            if sample.code in (8, 51, 127):  # ASCII BS, macOS kVK_Delete, DEL
                self._backspace_count += 1
            if self._last_key_ts is not None:
                dt_ms = sample.timestamp_ms - self._last_key_ts
                if 5.0 <= dt_ms <= 2000.0:
                    self._key_intervals.append(dt_ms)
            self._last_key_ts = sample.timestamp_ms

    def get_kinematics(self) -> Kinematics:
        speed_mean, speed_std = _mean_std(
            self._speeds, self._stats.speed_mean, self._stats.speed_std
        )
        iki_mean, iki_std = _mean_std(
            self._key_intervals,
            self._stats.inter_key_interval_mean_ms,
            self._stats.inter_key_interval_std_ms,
        )
        backspace_rate = (
            self._backspace_count / self._key_total
            if self._key_total > 0
            else self._stats.backspace_rate
        )
        return Kinematics(
            version=self._stats.version,
            speed_mean=speed_mean,
            speed_std=speed_std,
            accel_profile=self._stats.accel_profile,
            bezier_deviation_mean=self._stats.bezier_deviation_mean,
            bezier_deviation_std=self._stats.bezier_deviation_std,
            hover_before_click_mean_ms=self._stats.hover_before_click_mean_ms,
            hover_before_click_std_ms=self._stats.hover_before_click_std_ms,
            micro_jitter_px=self._stats.micro_jitter_px,
            inter_key_interval_mean_ms=iki_mean,
            inter_key_interval_std_ms=iki_std,
            word_burst_mean=self._stats.word_burst_mean,
            word_burst_std=self._stats.word_burst_std,
            backspace_rate=backspace_rate,
        )

    def import_kinematics(self, path: str | Path) -> Kinematics:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self._stats = Kinematics.from_dict(data)
        self._speeds.clear()
        self._key_intervals.clear()
        self._key_total = 0
        self._backspace_count = 0
        return self.get_kinematics()

    def export_kinematics(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(self.get_kinematics().to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return out
