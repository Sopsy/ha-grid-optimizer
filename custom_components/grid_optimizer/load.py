"""Learn typical household power for each local quarter-hour."""

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from math import isfinite
from statistics import median

import numpy as np
from numpy.typing import NDArray

from .load_heat import QUARTER as QUARTER
from .load_heat import (
    HeatHistory,
    HeatRow,
    fit_heat,
    heat_features,
    load_reduction,
    predict_burn,
)

_MAX_GAP = timedelta(minutes=20)
_ROUTINE_HISTORY = timedelta(weeks=8).total_seconds()
_ROUTINE_HALF_LIFE = timedelta(weeks=3).total_seconds()
_WEATHER_HISTORY = timedelta(days=730).total_seconds()
_WEATHER_HALF_LIFE = timedelta(days=180).total_seconds()
type WeatherContext = tuple[float | None, float | None]
type WeatherAt = Callable[[datetime], WeatherContext]
type WorkdayAt = Callable[[datetime], bool]
# Quarter start (Unix seconds), electrical kW, workday, °C, sunshine (0–1), thermal kW.
type LoadSample = tuple[float, float, bool, float | None, float | None, float | None]
type StoredSample = LoadSample | tuple[float, float, bool, float | None, float | None]
type PowerForecast = dict[datetime, float]
type WeightedSample = tuple[float, float, WeatherContext]
type TrainingSample = tuple[int, float, float, float, float | None]


@dataclass(frozen=True, slots=True)
class PowerForecasts:
    """Quarter-hour electrical load and external thermal power in kW."""

    load: PowerForecast
    heat: PowerForecast


def quarter_start(at: datetime) -> datetime:
    """Round a UTC timestamp down to its quarter-hour."""
    return at.replace(minute=at.minute // 15 * 15, second=0, microsecond=0)


def _local_slot(local: datetime) -> int:
    return local.hour * 4 + local.minute // 15


def average_load(forecast: PowerForecast, start: datetime, end: datetime) -> float:
    """Get the time-weighted load for a price interval, including a partial one."""
    cursor = start
    weighted = 0.0
    while cursor < end:
        begin = quarter_start(cursor)
        stop = min(end, begin + QUARTER)
        weighted += forecast[begin] * (stop - cursor).total_seconds()
        cursor = stop
    return weighted / (end - start).total_seconds()


class LoadProfile:
    """Learn from recent, complete quarters of household power readings."""

    def __init__(
        self,
        zone: tzinfo,
        samples: Sequence[StoredSample] | None = None,
        heating: Mapping[float, float] | None = None,
    ) -> None:
        self.zone = zone
        self.samples: list[LoadSample] = [
            (*sample, None) if len(sample) == 5 else sample for sample in samples or ()
        ]
        self.heating = dict(heating or {})
        self._energy_reading: tuple[datetime, float] | None = None
        self._energy_coverage = timedelta()
        self._energy_kwh = 0.0
        self.latest_kw: float | None = None
        self._heat_kw: float | None = None
        self._seen: datetime | None = None
        self._reset_quarter()

    def _reset_quarter(self) -> None:
        self._covered = timedelta()
        self._weighted = 0.0
        self._heat_covered = timedelta()
        self._heat_weighted = 0.0

    def prune(self, now: datetime) -> bool:
        """Drop expired samples, including from the stored history."""
        stamp = now.timestamp()
        recent = [
            sample
            for sample in self.samples
            if 0 <= stamp - sample[0] < _ROUTINE_HISTORY
            or (
                0 <= stamp - sample[0] < _WEATHER_HISTORY
                and sample[3] is not None
                and sample[0] % 3600 == 0
            )
        ]
        heating = {
            seen: kw
            for seen, kw in self.heating.items()
            if 0 <= stamp - seen < _ROUTINE_HISTORY
            or (0 <= stamp - seen < _WEATHER_HISTORY and seen % 3600 == 0)
        }
        changed = len(recent) != len(self.samples) or len(heating) != len(self.heating)
        self.samples = recent
        self.heating = heating
        return changed

    def observe_heating(self, at: datetime, kwh: float | None) -> bool:
        """Convert cumulative metered electricity into complete quarter averages."""
        previous = self._energy_reading
        self._energy_reading = (at, kwh) if kwh is not None else None
        if previous is not None and kwh is not None:
            cursor, old_kwh = previous
            if at == cursor and kwh == old_kwh:
                return False
            elapsed = at - cursor
            if timedelta() < elapsed <= _MAX_GAP and kwh >= old_kwh:
                rate = (kwh - old_kwh) / (elapsed / timedelta(hours=1))
                if isfinite(rate):
                    return self._record_heating(cursor, at, rate)
        self._energy_coverage = timedelta()
        self._energy_kwh = 0.0
        return False

    def _record_heating(self, cursor: datetime, at: datetime, kw: float) -> bool:
        learned = False
        while cursor < at:
            start = quarter_start(cursor)
            end = start + QUARTER
            stop = min(at, end)
            duration = stop - cursor
            self._energy_coverage += duration
            self._energy_kwh += kw * (duration / timedelta(hours=1))
            if stop == end:
                if self._energy_coverage == QUARTER:
                    self.heating[start.timestamp()] = self._energy_kwh * 4
                    learned = True
                self._energy_coverage = timedelta()
                self._energy_kwh = 0.0
            cursor = stop
        return learned

    def observe(
        self,
        now: datetime,
        kw: float | None,
        workday: WorkdayAt | None = None,
        weather: WeatherAt | None = None,
        heat_kw: float | None = None,
    ) -> bool:
        """Record a reading; return whether a fully observed quarter was learned."""
        cursor, previous = self._seen, self.latest_kw
        self._seen, self.latest_kw = now, kw
        previous_heat = self._heat_kw
        self._heat_kw = heat_kw if heat_kw is None or heat_kw >= 0.05 else 0.0
        if cursor is None or not timedelta() <= now - cursor <= _MAX_GAP:
            self._reset_quarter()
            return False

        learned = False
        while cursor < now:
            start = quarter_start(cursor)
            end = start + QUARTER
            stop = min(now, end)
            duration = stop - cursor
            if previous is not None:
                self._covered += duration
                self._weighted += previous * duration.total_seconds()
            if previous_heat is not None:
                self._heat_covered += duration
                self._heat_weighted += previous_heat * duration.total_seconds()
            if stop == end:
                if self._covered == QUARTER:
                    context = weather(start + QUARTER / 2) if weather else (None, None)
                    self.samples.append(
                        (
                            start.timestamp(),
                            self._weighted / QUARTER.total_seconds(),
                            (workday or self._weekday)(start),
                            *context,
                            self._heat_weighted / QUARTER.total_seconds()
                            if self._heat_covered == QUARTER
                            else None,
                        )
                    )
                    learned = True
                self._reset_quarter()
            cursor = stop
        return learned

    def _weekday(self, start: datetime) -> bool:
        return start.astimezone(self.zone).weekday() < 5

    def snapshot(self) -> LoadProfile:
        """Copy the observations before fitting and predicting in the executor."""
        profile = copy(self)
        profile.samples = self.samples.copy()
        profile.heating = self.heating.copy()
        return profile

    def _heat_history(self, stamp: float) -> tuple[HeatHistory, list[HeatRow]]:
        history, rows = {}, []
        for seen, load, workday, temp, sun, power in self.samples:
            age = stamp - seen
            if power is None or not 0 <= age < _ROUTINE_HISTORY:
                continue
            group = (
                _local_slot(datetime.fromtimestamp(seen, self.zone)),
                workday,
                int(temp // 4) if temp is not None else None,
                int(sun // 0.25) if sun is not None else None,
            )
            history[seen] = power
            rows.append((seen, group, 2 ** (-age / _ROUTINE_HALF_LIFE), load))
        return history, rows

    def forecast(
        self,
        now: datetime,
        end: datetime,
        workday: WorkdayAt | None = None,
        weather: WeatherAt | None = None,
    ) -> PowerForecasts:
        """Estimate household demand and the continuation of an active burn."""
        stamp = now.timestamp()
        buckets: dict[int, list[WeightedSample]] = defaultdict(list)
        training: list[TrainingSample] = []
        heating_buckets: dict[int, list[WeightedSample]] = defaultdict(list)
        heating_training: list[TrainingSample] = []
        other_buckets: dict[int, list[WeightedSample]] = defaultdict(list)
        history, heat_rows = self._heat_history(stamp)
        start = current = quarter_start(now)
        steps = (end - start - datetime.resolution) // QUARTER
        heat_kw = self._heat_kw if self._seen == now else None
        curve: list[float] = []
        if heat_kw is not None and steps >= 0:
            if heat_kw > 0:
                curve = [
                    heat_kw,
                    *predict_burn(history, start.timestamp(), heat_kw, steps),
                ]
            else:
                curve = [0.0] * (steps + 1)
        heat_forecast = {start + i * QUARTER: kw for i, kw in enumerate(curve)}
        heat_response = fit_heat(history, heat_rows)
        direct, delayed = heat_response
        heat_learned = any(heat_response)
        for seen, kw, is_workday, temperature, sunshine, heat in self.samples:
            age = stamp - seen
            if not 0 <= age < _WEATHER_HISTORY:
                continue
            slot = _local_slot(datetime.fromtimestamp(seen, self.zone)) + 96 * (
                not is_workday
            )
            features = heat_features(history, seen) if heat_learned else None
            heating = self.heating.get(seen)
            other = kw - heating if heating is not None and heating <= kw else None
            if features is not None:
                # Build the routine and weather profiles as if the fireplace were off.
                kw += direct * features[0] + delayed * features[1]
            if age < _ROUTINE_HISTORY:
                weight = 2 ** (-age / _ROUTINE_HALF_LIFE)
                context = temperature, sunshine
                buckets[slot].append((weight, kw, context))
                if other is not None:
                    heating_buckets[slot].append((weight, kw - other, context))
                    other_buckets[slot].append((weight, other, context))
            if (
                weather
                and temperature is not None
                and seen % 3600 == 0
                and not (heat_learned and heat and features is None)
            ):
                # Learn from changes within each clock slot, day type, and 8-week block.
                group = slot + 192 * int(age / _ROUTINE_HISTORY)
                weight = 2 ** (-age / _WEATHER_HALF_LIFE)
                training.append((group, weight, kw, temperature, sunshine))
                if other is not None:
                    heating_training.append(
                        (group, weight, kw - other, temperature, sunshine)
                    )

        typical = {key: _weighted_mean(rows) for key, rows in buckets.items()}
        split = {
            key: (_weighted_mean(rows), _weighted_mean(other_buckets[key]))
            for key, rows in heating_buckets.items()
            if len(rows) >= 3
        }
        baseline = median(typical.values()) if typical else self.latest_kw
        if baseline is None:
            return PowerForecasts({}, heat_forecast)
        response = _fit_weather(training) if len(training) >= 8 else None
        heating_response = (
            _fit_weather(heating_training) if len(heating_training) >= 8 else None
        )

        result: PowerForecast = {}
        reduction = load_reduction(
            history, start.timestamp(), curve, heat_response, steps
        )
        while start < end:
            if start == current and self._seen == now and self._covered:
                kw = self._weighted / self._covered.total_seconds()
            else:
                slot = _local_slot(start.astimezone(self.zone))
                is_workday = (workday or self._weekday)(start)
                key = slot + 96 * (not is_workday)
                if key not in typical:
                    key = slot + 96 * is_workday
                saved_kw = reduction.get(start.timestamp(), 0.0)
                if key in split:
                    heating_kw, other_kw = split[key]
                    if weather and heating_response is not None:
                        heating_kw += _weather_adjustment(
                            heating_response,
                            heating_buckets[key],
                            weather(start + QUARTER / 2),
                        )
                    kw = other_kw + max(0.0, heating_kw - saved_kw)
                else:
                    kw = typical.get(key, baseline)
                    if weather and response is not None and key in buckets:
                        kw += _weather_adjustment(
                            response, buckets[key], weather(start + QUARTER / 2)
                        )
                    kw -= saved_kw
            result[start] = max(0.0, kw)
            start += QUARTER
        return PowerForecasts(result, heat_forecast)


def _weighted_mean(rows: list[WeightedSample]) -> float:
    return sum(weight * kw for weight, kw, _ in rows) / sum(
        weight for weight, _, _ in rows
    )


def _fit_weather(rows: list[TrainingSample]) -> tuple[list[float], float, float]:
    group_ids, weights, kw, temperature, sunshine = np.asarray(rows, dtype=np.float64).T
    groups = group_ids.astype(int)
    scale = np.sqrt(weights)

    def centered(values: NDArray[np.float64]) -> NDArray[np.float64]:
        valid = np.isfinite(values)
        known = groups[valid]
        counts = np.bincount(known, weights=weights[valid], minlength=groups.max() + 1)
        sums = np.bincount(
            known, weights=weights[valid] * values[valid], minlength=len(counts)
        )
        result = np.zeros_like(values)
        result[valid] = (values[valid] - sums[known] / counts[known]) * scale[valid]
        return result

    heating = np.maximum(0, 18 - temperature) / 10
    cooling = np.maximum(0, temperature - 22) / 10
    sun = sunshine / 0.3
    design = np.column_stack(
        [centered(x) for x in (heating, cooling, heating * sun, cooling * sun)]
    )
    # Shrink weakly supported coefficients rather than extrapolating from a few readings.
    coefficients = np.linalg.solve(
        design.T @ design + np.diag([8, 8, 4, 4]), design.T @ centered(kw)
    )
    return (
        [float(coefficient) for coefficient in coefficients],
        float(temperature.min()) - 5,
        float(temperature.max()) + 5,
    )


def _weather_adjustment(
    response: tuple[list[float], float, float],
    recent: list[WeightedSample],
    target: WeatherContext,
) -> float:
    temperature, sunshine = target
    if temperature is None:
        return 0.0
    (heat, cool, heat_sun, cool_sun), minimum, maximum = response
    temperature = min(max(temperature, minimum), maximum)

    def effects(temp: float, sun: float | None) -> tuple[float, float]:
        heating, cooling = max(0.0, 18 - temp) / 10, max(0.0, temp - 22) / 10
        return (
            heat * heating + cool * cooling,
            (heat_sun * heating + cool_sun * cooling) * (sun or 0) / 0.3,
        )

    target_temp, target_sun = effects(temperature, sunshine)
    temp_weight = sun_weight = 0.0
    delta = solar_delta = 0.0
    for weight, _, (observed_temp, observed_sun) in recent:
        if observed_temp is not None:
            actual_temp, actual_sun = effects(observed_temp, observed_sun)
            temp_weight += weight
            delta += weight * (target_temp - actual_temp)
            if sunshine is not None and observed_sun is not None:
                sun_weight += weight
                solar_delta += weight * (target_sun - actual_sun)
    return (delta / temp_weight if temp_weight else 0) + (
        solar_delta / sun_weight if sun_weight else 0
    )
