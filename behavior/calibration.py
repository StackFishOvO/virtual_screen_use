"""Interactive mouse calibration to derive a user kinematics profile without background recording."""

from __future__ import annotations

from dataclasses import dataclass
import math
import statistics
from typing import Any


@dataclass
class CalibrationTrial:
    start_x: float
    start_y: float
    target_x: float
    target_y: float
    path_points: list[tuple[float, float]]
    duration_ms: float
    hover_ms: float = 80.0


def _point_to_line_distance(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    denom = math.hypot(dx, dy)
    if denom < 1e-6:
        return 0.0
    return abs(dy * px - dx * py + x2 * y1 - y2 * x1) / denom


def compute_kinematics_profile(trials: list[CalibrationTrial]) -> dict[str, Any]:
    """Compute a kinematics profile from a small set of user target-click trials."""
    if not trials:
        raise ValueError("at least one calibration trial is required")

    speeds: list[float] = []
    deviations: list[float] = []
    hovers: list[float] = []

    for t in trials:
        dist = math.hypot(t.target_x - t.start_x, t.target_y - t.start_y)
        dur_s = max(0.01, t.duration_ms / 1000.0)
        speeds.append(dist / dur_s)
        hovers.append(max(0.0, float(t.hover_ms)))

        if dist > 1e-3 and t.path_points:
            max_dev = max(
                _point_to_line_distance(px, py, t.start_x, t.start_y, t.target_x, t.target_y)
                for px, py in t.path_points
            )
            deviations.append(min(1.0, max_dev / dist))
        else:
            deviations.append(0.15)

    return {
        "version": 1,
        "source": "interactive_calibration",
        "trials": len(trials),
        "mouse": {
            "speed_mean": round(statistics.fmean(speeds), 2),
            "speed_std": round(statistics.pstdev(speeds) if len(speeds) > 1 else 0.0, 2),
            "accel_profile": "ease_out_cubic",
            "bezier_deviation_mean": round(statistics.fmean(deviations), 4),
            "bezier_deviation_std": round(statistics.pstdev(deviations) if len(deviations) > 1 else 0.0, 4),
            "hover_before_click_ms": {
                "mean": round(statistics.fmean(hovers), 2),
                "std": round(statistics.pstdev(hovers) if len(hovers) > 1 else 0.0, 2),
            },
            "micro_jitter_px": 0.5,
        },
    }
