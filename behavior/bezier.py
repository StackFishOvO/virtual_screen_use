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


def _retime_path(
    path: list[tuple[int, int, float]],
    total_ms: float,
) -> list[tuple[int, int, float]]:
    """Scale the delays of a path so their sum is ``total_ms``.

    The first point always keeps delay 0.  If the source path has no usable
    timing information, the duration is split evenly across the remaining
    points.
    """
    if len(path) <= 1:
        return [(path[0][0], path[0][1], 0.0)] if path else []
    weights = [0.0] + [max(0.0, float(point[2])) for point in path[1:]]
    weight_sum = sum(weights)
    if weight_sum <= 0.0:
        weights = [0.0] + [1.0] * (len(path) - 1)
        weight_sum = float(len(path) - 1)
    scale = max(0.0, float(total_ms)) / weight_sum
    return [
        (x, y, 0.0 if index == 0 else round(weight * scale, 2))
        for index, ((x, y, _ignored), weight) in enumerate(zip(path, weights))
    ]


def generate_motion_path(
    start: tuple[int, int],
    end: tuple[int, int],
    kinematics: Kinematics | None = None,
    *,
    style: str = "bezier",
    steps: int | None = None,
    motion_mode: str = "human",
    speed_px_per_sec: float | None = None,
    min_duration_ms: float = 80.0,
    max_duration_ms: float = 4000.0,
    steps_per_second: float = 0.0,
    seed: int | None = None,
) -> list[tuple[int, int, float]]:
    """Generate a timed mouse path for all pointer-moving operations.

    ``motion_mode="instant"`` deliberately collapses the motion to a start and
    end point so tests can request fast, deterministic actions.  ``human``
    keeps the multi-frame path, supports ``bezier``/``linear`` shapes, and
    clamps the total duration.  Every point is ``(x, y, delay_ms_after_point)``
    and the last point is always the exact destination.
    """
    if style not in ("bezier", "linear"):
        raise ValueError(f"unsupported mouse style: {style}")
    if motion_mode not in ("human", "instant"):
        raise ValueError(f"unsupported mouse motion mode: {motion_mode}")

    sx, sy = int(start[0]), int(start[1])
    ex, ey = int(end[0]), int(end[1])
    if motion_mode == "instant":
        if (sx, sy) == (ex, ey):
            return [(ex, ey, 0.0)]
        return [(sx, sy, 0.0), (ex, ey, 0.0)]

    k = kinematics or DEFAULT_KINEMATICS
    dist = math.hypot(ex - sx, ey - sy)
    if dist < 1e-6:
        return [(ex, ey, 0.0)]

    override = float(speed_px_per_sec) if speed_px_per_sec and speed_px_per_sec > 0 else None
    rough_speed = override if override is not None else max(80.0, float(k.speed_mean))
    rough_total_ms = (dist / rough_speed) * 1000.0

    if steps is not None:
        frame_count = max(2, int(steps))
    elif steps_per_second and steps_per_second > 0:
        frame_count = max(2, int(round(rough_total_ms / 1000.0 * float(steps_per_second))) + 1)
    else:
        frame_count = 40

    if style == "bezier":
        path = generate_mouse_path(start, end, k, steps=frame_count, seed=seed)
    else:
        path = []
        for index in range(frame_count):
            raw_t = index / (frame_count - 1)
            eased_t = _ease_out_cubic(raw_t)
            px = sx + (ex - sx) * eased_t
            py = sy + (ey - sy) * eased_t
            delay = 0.0 if index == 0 else 1.0
            path.append((int(round(px)), int(round(py)), delay))
        path[-1] = (ex, ey, path[-1][2])

    if override is not None:
        total_ms = (dist / override) * 1000.0
    elif style == "linear":
        total_ms = (dist / max(80.0, float(k.speed_mean))) * 1000.0
    else:
        total_ms = sum(point[2] for point in path)

    lower = max(0.0, float(min_duration_ms))
    if dist < 16:
        lower = min(lower, 30.0)
    upper = max(lower, float(max_duration_ms))
    total_ms = min(max(total_ms, lower), upper)
    return _retime_path(path, total_ms)
