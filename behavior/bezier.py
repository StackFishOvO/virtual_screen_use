"""Cubic Bézier mouse trajectory generation."""

from __future__ import annotations

import math
import random

from .kinematics import DEFAULT_KINEMATICS, Kinematics


def _ease_out_cubic(t: float) -> float:
    return 1.0 - (1.0 - t) ** 3


def _cubic_bezier(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    t: float,
) -> tuple[float, float]:
    u = 1.0 - t
    x = (u**3) * p0[0] + 3 * (u**2) * t * p1[0] + 3 * u * (t**2) * p2[0] + (t**3) * p3[0]
    y = (u**3) * p0[1] + 3 * (u**2) * t * p1[1] + 3 * u * (t**2) * p2[1] + (t**3) * p3[1]
    return x, y


def generate_mouse_path(
    start: tuple[int, int],
    end: tuple[int, int],
    kinematics: Kinematics | None = None,
    steps: int = 50,
    seed: int | None = None,
) -> list[tuple[int, int, float]]:
    """Generate [(x, y, delay_ms), ...] from start to end using a cubic Bézier curve."""
    if steps < 2:
        steps = 2
    k = kinematics or DEFAULT_KINEMATICS
    rng = random.Random(seed)

    x0, y0 = float(start[0]), float(start[1])
    x1, y1 = float(end[0]), float(end[1])
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy)
    if dist < 1e-6:
        return [(int(round(x1)), int(round(y1)), 0.0)]

    # Perpendicular unit vector
    nx, ny = -dy / dist, dx / dist

    def sample_offset() -> float:
        dev = rng.gauss(k.bezier_deviation_mean, max(0.0, k.bezier_deviation_std))
        dev = max(-0.5, min(0.5, dev))
        sign = -1.0 if rng.random() < 0.5 else 1.0
        return sign * dev * dist

    # 1–2 control points sampled around t=0.3 and t=0.7
    use_two = rng.random() < 0.75
    off1 = sample_offset()
    p1 = (x0 + 0.3 * dx + nx * off1, y0 + 0.3 * dy + ny * off1)
    if use_two:
        off2 = sample_offset()
        p2 = (x0 + 0.7 * dx + nx * off2, y0 + 0.7 * dy + ny * off2)
    else:
        p2 = (x0 + 0.7 * dx + nx * off1 * 0.5, y0 + 0.7 * dy + ny * off1 * 0.5)

    # Duration based on recorded speed distribution
    speed = max(80.0, rng.gauss(k.speed_mean, max(1.0, k.speed_std)))
    total_ms = max(40.0, (dist / speed) * 1000.0)
    per_step_ms = total_ms / (steps - 1)

    path: list[tuple[int, int, float]] = []
    jitter = max(0.0, k.micro_jitter_px)
    for i in range(steps):
        raw_t = i / (steps - 1)
        eased_t = _ease_out_cubic(raw_t)
        px, py = _cubic_bezier((x0, y0), p1, p2, (x1, y1), eased_t)
        if 0 < i < steps - 1 and jitter > 0:
            px += rng.uniform(-jitter, jitter)
            py += rng.uniform(-jitter, jitter)
        delay_ms = 0.0 if i == 0 else max(1.0, per_step_ms * rng.uniform(0.8, 1.2))
        path.append((int(round(px)), int(round(py)), round(delay_ms, 2)))

    # Ensure exact endpoint
    path[-1] = (int(end[0]), int(end[1]), path[-1][2])
    return path
