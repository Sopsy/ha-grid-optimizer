"""Learn load reductions from a measured external heat source."""

from collections import defaultdict
from datetime import timedelta
from statistics import median

import numpy as np
from scipy.optimize import nnls

QUARTER = timedelta(minutes=15)
_STEP = QUARTER.total_seconds()

type HeatHistory = dict[float, float]
type HeatFeatures = tuple[float, float]
type HeatGroup = tuple[int, bool, int | None, int | None]
type HeatRow = tuple[float, HeatGroup, float, float]


def heat_features(history: HeatHistory, stamp: float) -> HeatFeatures | None:
    """Use current heat and the average of the two preceding quarters."""
    if stamp in history and stamp - _STEP in history and stamp - 2 * _STEP in history:
        return history[stamp], (history[stamp - _STEP] + history[stamp - 2 * _STEP]) / 2
    return None


def fit_heat(history: HeatHistory, rows: list[HeatRow]) -> HeatFeatures:
    """Fit only load reductions, comparing active and idle readings in context."""
    if sum(kw > 0 and history.get(at - _STEP) == 0 for at, kw in history.items()) < 3:
        return 0.0, 0.0

    groups: dict[HeatGroup, list[tuple[float, float, float, float]]] = defaultdict(list)
    for stamp, group, weight, load in rows:
        if (features := heat_features(history, stamp)) is not None:
            groups[group].append((weight, load, *features))

    design, targets = [], []
    active = idle = 0
    for rows_in_group in groups.values():
        weights, loads, direct_heat, delayed_heat = np.asarray(
            rows_in_group, dtype=np.float64
        ).T
        inputs = np.column_stack((direct_heat, delayed_heat))
        on = inputs.any(axis=1)
        if on.all() or not on.any():
            continue
        active += int(on.sum())
        idle += int((~on).sum())
        scale = np.sqrt(weights)
        design.append(
            (inputs - np.average(inputs, axis=0, weights=weights)) * scale[:, None]
        )
        targets.append((np.average(loads, weights=weights) - loads) * scale)

    if min(active, idle) < 8:
        return 0.0, 0.0
    direct, delayed = nnls(
        np.vstack([*design, 2 * np.eye(2)]), np.concatenate([*targets, np.zeros(2)])
    )[0]
    return float(direct), float(delayed)


def predict_burn(
    history: HeatHistory, stamp: float, current: float, steps: int
) -> list[float]:
    """Follow similar points in earlier burns up to the requested horizon."""
    previous = history.get(stamp - _STEP)
    if not current or previous is None or steps <= 0:
        return []

    # Only observed idle separates the current burn from older readings.
    last_idle = max(
        (at for at, kw in history.items() if at < stamp and not kw), default=None
    )
    if last_idle is None:
        return []

    slope = current - previous
    tolerance = max(0.5, current / 2)
    matches = []
    best: tuple[float, float] | None = None
    for at in sorted(history):
        if at >= last_idle:
            break
        kw = history[at]
        prior = history.get(at - _STEP)
        following = history.get(at + _STEP)
        if kw and prior is not None and following is not None:
            distance = abs(current - kw) + abs(slope - (kw - prior))
            if distance <= tolerance and (best is None or distance < best[0]):
                best = distance, at
        if best is not None and not following:
            matches.append(best)
            best = None

    curves = []
    for _, at in sorted(matches)[:5]:
        continuation = []
        for step in range(1, steps + 1):
            power = history.get(at + step * _STEP)
            if power is None:
                break
            if power == 0:
                continuation.extend([0.0] * (steps + 1 - step))
                break
            continuation.append(power)
        curves.append(continuation)

    result = []
    for step in range(steps):
        powers = [curve[step] for curve in curves if step < len(curve)]
        if len(powers) * 2 <= len(curves):
            break
        result.append(median(powers))
    return result


def load_reduction(
    history: HeatHistory,
    stamp: float,
    forecast: list[float],
    response: HeatFeatures,
    steps: int,
) -> dict[float, float]:
    """Apply the learned response only to future quarters, including the cooldown."""
    if not forecast or not any(response) or steps <= 0:
        return {}
    direct, delayed = response
    previous = history.get(stamp - _STEP, 0.0)
    curve = [previous, *forecast, 0.0, 0.0]
    return {
        stamp + i * _STEP: direct * power + delayed * (prior + prev) / 2
        for i, (prior, prev, power) in enumerate(
            zip(curve[:-2], curve[1:-1], curve[2:], strict=True), 1
        )
        if i <= steps
    }
