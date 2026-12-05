"""Learn typical household power for each local quarter-hour."""

from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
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
_HOUR = timedelta(hours=1)
_QUARTER_SECONDS = QUARTER.total_seconds()
_QUARTERS_PER_DAY = 96
_ROUTINE_HISTORY = timedelta(weeks=8).total_seconds()
_ROUTINE_HALF_LIFE = timedelta(weeks=3).total_seconds()
_WEATHER_HISTORY = timedelta(days=730).total_seconds()
_WEATHER_HALF_LIFE = timedelta(days=180).total_seconds()
type WeatherContext = tuple[float | None, float | None]
type WeatherAt = Callable[[datetime], WeatherContext]
type WorkdayAt = Callable[[datetime], bool]
# Quarter start (Unix seconds), electrical kW, workday, °C, sunshine (0–1), thermal kW.
type LoadSample = tuple[float, float, bool, float | None, float | None, float | None]
type PowerForecast = dict[datetime, float]
# Weight, weather-sensitive kW, weather context, separate non-heating kW (if metered).
type WeightedSample = tuple[float, float, WeatherContext, float]
type TrainingSample = tuple[int, float, float, float, float | None]


@dataclass(frozen=True, slots=True)
class LoadDeviation:
    """Measured and model-predicted household power in kW for a completed quarter."""

    start: datetime
    end: datetime
    measured_kw: float
    forecast_kw: float


@dataclass(frozen=True, slots=True)
class PowerForecasts:
    """Quarter-hour electrical load and external thermal power in kW."""

    load: PowerForecast
    heat: PowerForecast
    deviation: LoadDeviation | None = None


def quarter_start(at: datetime) -> datetime:
    """Round a UTC timestamp down to its quarter-hour."""
    return at.replace(minute=at.minute // 15 * 15, second=0, microsecond=0)


def _local_slot(local: datetime) -> int:
    return local.hour * 4 + local.minute // 15


def _quarter_spans(
    cursor: datetime, end: datetime
) -> Iterator[tuple[datetime, timedelta, bool]]:
    while cursor < end:
        begin = quarter_start(cursor)
        boundary = begin + QUARTER
        stop = min(end, boundary)
        yield begin, stop - cursor, stop == boundary
        cursor = stop


def average_load(forecast: PowerForecast, start: datetime, end: datetime) -> float:
    """Get the time-weighted load for a price interval, including a partial one."""
    weighted = 0.0
    for begin, duration, _ in _quarter_spans(start, end):
        weighted += forecast[begin] * duration.total_seconds()
    return weighted / (end - start).total_seconds()


@dataclass(slots=True)
class _QuarterAccumulator:
    """Integrate piecewise-constant readings across one 15-minute UTC quarter."""

    covered: timedelta = timedelta()
    weighted: float = 0.0

    def reset(self) -> None:
        self.covered = timedelta()
        self.weighted = 0.0

    def add(self, value: float | None, duration: timedelta) -> None:
        if value is not None:
            self.covered += duration
            self.weighted += value * duration.total_seconds()

    def mean(self) -> float | None:
        return self.weighted / _QUARTER_SECONDS if self.covered == QUARTER else None


class QuarterEnergy:
    """Split cumulative energy readings into fully observed UTC quarters."""

    def __init__(self) -> None:
        self._reading: tuple[datetime, float] | None = None
        self._quarter = _QuarterAccumulator()

    def observe(self, at: datetime, kwh: float | None) -> list[tuple[float, float]]:
        """Return completed quarters as (start timestamp, kWh) pairs."""
        previous = self._reading
        self._reading = (at, kwh) if kwh is not None else None
        if previous is not None and kwh is not None:
            cursor, old_kwh = previous
            if at == cursor and kwh == old_kwh:
                return []
            elapsed = at - cursor
            if timedelta() < elapsed <= _MAX_GAP and kwh >= old_kwh:
                kw = (kwh - old_kwh) / (elapsed / _HOUR)
                if isfinite(kw):
                    completed = []
                    for start, duration, ends_quarter in _quarter_spans(cursor, at):
                        self._quarter.add(kw, duration)
                        if ends_quarter:
                            if (mean_kw := self._quarter.mean()) is not None:
                                completed.append((start.timestamp(), mean_kw / 4))
                            self._quarter.reset()
                    return completed
        self._quarter.reset()
        return []


@dataclass(slots=True)
class _FittedModel:
    history: HeatHistory
    heat_response: tuple[float, float]
    buckets: dict[tuple[int, bool], list[WeightedSample]]
    typical: dict[tuple[int, bool], tuple[float, float]]
    whole_house: list[float]
    response: dict[bool, tuple[list[float], float, float] | None]

    def predict(
        self,
        zone: tzinfo,
        start: datetime,
        is_workday: bool,
        baseline: float,
        weather_context: WeatherContext | None,
        heat_reduction: float,
    ) -> float:
        slot = _local_slot(start.astimezone(zone))
        key = slot + _QUARTERS_PER_DAY * (not is_workday)
        if (key, False) not in self.typical:
            key = slot + _QUARTERS_PER_DAY * is_workday
        metered = (key, True) in self.typical
        kw, other_kw = self.typical.get((key, metered), (baseline, 0.0))
        if (
            weather_context is not None
            and (model := self.response[metered]) is not None
            and (rows := self.buckets.get((key, metered)))
        ):
            kw += _weather_adjustment(model, rows, weather_context)
        return max(0.0, other_kw + max(0.0, kw - heat_reduction))


class LoadProfile:
    """Learn from recent, complete quarters of household power readings."""

    def __init__(
        self,
        zone: tzinfo,
        samples: Sequence[LoadSample] | None = None,
        heating: Mapping[float, float] | None = None,
    ) -> None:
        self.zone = zone
        self.samples = list(samples or ())
        self.heating = dict(heating or {})
        self._heating_meter = QuarterEnergy()
        self.latest_kw: float | None = None
        self._heat_kw: float | None = None
        self._seen: datetime | None = None
        self._quarter = _QuarterAccumulator()
        self._heat_quarter = _QuarterAccumulator()

    def _reset_quarter(self) -> None:
        self._quarter.reset()
        self._heat_quarter.reset()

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
        retained_weather = {
            sample[0] for sample in recent if stamp - sample[0] >= _ROUTINE_HISTORY
        }
        heating = {
            seen: kw
            for seen, kw in self.heating.items()
            if 0 <= stamp - seen < _ROUTINE_HISTORY or seen in retained_weather
        }
        changed = len(recent) != len(self.samples) or len(heating) != len(self.heating)
        self.samples = recent
        self.heating = heating
        return changed

    def observe_heating(self, at: datetime, kwh: float | None) -> bool:
        """Convert cumulative metered electricity into complete quarter averages."""
        completed = self._heating_meter.observe(at, kwh)
        self.heating.update((start, energy * 4) for start, energy in completed)
        return bool(completed)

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
        for start, duration, ends_quarter in _quarter_spans(cursor, now):
            self._quarter.add(previous, duration)
            self._heat_quarter.add(previous_heat, duration)
            if ends_quarter:
                if (mean_kw := self._quarter.mean()) is not None:
                    context = weather(start + QUARTER / 2) if weather else (None, None)
                    self.samples.append(
                        (
                            start.timestamp(),
                            mean_kw,
                            (workday or self._weekday)(start),
                            *context,
                            self._heat_quarter.mean(),
                        )
                    )
                    learned = True
                self._reset_quarter()
        return learned

    def _weekday(self, start: datetime) -> bool:
        return start.astimezone(self.zone).weekday() < 5

    def snapshot(self) -> LoadProfile:
        """Copy the observations before fitting and predicting in the executor."""
        profile = copy(self)
        profile.samples = self.samples.copy()
        profile.heating = self.heating.copy()
        profile._quarter = copy(self._quarter)
        return profile

    def _slot_lookup(self) -> Callable[[float], int]:
        cache: dict[int, int] = {}
        zone = self.zone

        def slot_at(seen: float) -> int:
            whole = int(seen)
            hour = whole // 3600
            if (base := cache.get(hour)) is None:
                base = cache[hour] = _local_slot(
                    datetime.fromtimestamp(hour * 3600, zone)
                )
            return (base + (whole % 3600) // 900) % _QUARTERS_PER_DAY

        return slot_at

    def _heat_history(
        self, stamp: float, before: float, slot_at: Callable[[float], int]
    ) -> tuple[HeatHistory, list[HeatRow]]:
        history: HeatHistory = {}
        rows: list[HeatRow] = []
        for seen, load, workday, temp, sun, power in reversed(self.samples):
            age = stamp - seen
            if age >= _ROUTINE_HISTORY:
                break
            if power is None or age < 0 or seen >= before:
                continue
            group = (
                slot_at(seen),
                workday,
                int(temp // 4) if temp is not None else None,
                int(sun // 0.25) if sun is not None else None,
            )
            history[seen] = power
            rows.append((seen, group, 2 ** (-age / _ROUTINE_HALF_LIFE), load))
        rows.reverse()
        return history, rows

    def _fit(
        self,
        stamp: float,
        before: float,
        slot_at: Callable[[float], int],
        *,
        use_weather: bool,
    ) -> _FittedModel:
        buckets: dict[tuple[int, bool], list[WeightedSample]] = defaultdict(list)
        training: dict[bool, list[TrainingSample]] = {False: [], True: []}
        history, heat_rows = self._heat_history(stamp, before, slot_at)
        heat_response = fit_heat(history, heat_rows)
        direct, delayed = heat_response
        heat_learned = any(heat_response)
        for seen, kw, is_workday, temperature, sunshine, heat in self.samples:
            if seen >= before:
                continue
            age = stamp - seen
            if not 0 <= age < _WEATHER_HISTORY:
                continue
            recent = age < _ROUTINE_HISTORY
            training_temp = temperature if use_weather and seen % 3600 == 0 else None
            if not recent and training_temp is None:
                continue
            slot = slot_at(seen) + _QUARTERS_PER_DAY * (not is_workday)
            features = heat_features(history, seen) if heat_learned else None
            heating = self.heating.get(seen)
            other = kw - heating if heating is not None and heating <= kw else None
            if features is not None:
                # Build the routine and weather profiles as if the fireplace were off.
                kw += direct * features[0] + delayed * features[1]
            demand = [(False, kw, 0.0)]
            if other is not None:
                demand.append((True, kw - other, other))
            if recent:
                weight = 2 ** (-age / _ROUTINE_HALF_LIFE)
                for metered, weather_kw, other_kw in demand:
                    buckets[slot, metered].append(
                        (weight, weather_kw, (temperature, sunshine), other_kw)
                    )
            if training_temp is not None and not (
                heat_learned and heat and features is None
            ):
                # Learn from changes within each clock slot, day type, and 8-week block.
                group = slot + 2 * _QUARTERS_PER_DAY * int(age / _ROUTINE_HISTORY)
                weight = 2 ** (-age / _WEATHER_HALF_LIFE)
                for metered, weather_kw, _ in demand:
                    training[metered].append(
                        (group, weight, weather_kw, training_temp, sunshine)
                    )

        typical = {
            key: _routine_power(rows)
            for key, rows in buckets.items()
            if not key[1] or len(rows) >= 3
        }
        whole_house = [kw for (_, metered), (kw, _) in typical.items() if not metered]
        response = {metered: _fit_weather(rows) for metered, rows in training.items()}
        return _FittedModel(
            history, heat_response, buckets, typical, whole_house, response
        )

    def _deviation(
        self,
        current: datetime,
        slot_at: Callable[[float], int],
        workday_at: WorkdayAt,
        *,
        use_weather: bool,
    ) -> LoadDeviation | None:
        previous = current - QUARTER
        previous_stamp = previous.timestamp()
        sample = next(
            (row for row in reversed(self.samples) if row[0] <= previous_stamp),
            None,
        )
        if sample is None or sample[0] != previous_stamp:
            return None
        _, measured_kw, _, temp, sun, heat = sample
        model = self._fit(
            previous_stamp, previous_stamp, slot_at, use_weather=use_weather
        )
        if not model.whole_house:
            return None
        direct, delayed = model.heat_response
        if (any(model.heat_response) and heat is None) or (
            use_weather and temp is None and any(model.response.values())
        ):
            return None
        heat_reduction = (
            direct * heat
            + delayed
            * (
                model.history.get(previous_stamp - _QUARTER_SECONDS, 0.0)
                + model.history.get(previous_stamp - 2 * _QUARTER_SECONDS, 0.0)
            )
            / 2
            if heat is not None and any(model.heat_response)
            else 0.0
        )
        forecast_kw = model.predict(
            self.zone,
            previous,
            workday_at(previous),
            median(model.whole_house),
            (temp, sun) if use_weather else None,
            heat_reduction,
        )
        return LoadDeviation(previous, current, measured_kw, forecast_kw)

    def forecast(
        self,
        now: datetime,
        end: datetime,
        workday: WorkdayAt | None = None,
        weather: WeatherAt | None = None,
    ) -> PowerForecasts:
        """Estimate household demand and the continuation of an active burn."""
        stamp = now.timestamp()
        slot_at = self._slot_lookup()
        workday_at = workday or self._weekday
        use_weather = weather is not None
        model = self._fit(stamp, stamp + 1, slot_at, use_weather=use_weather)
        start = current = quarter_start(now)
        current_stamp = current.timestamp()
        steps = (end - start - datetime.resolution) // QUARTER
        fresh = self._seen is not None and timedelta() <= now - self._seen <= _MAX_GAP
        heat_kw = self._heat_kw if fresh else None
        curve: list[float] = []
        if heat_kw is not None and steps >= 0:
            curve = (
                [heat_kw, *predict_burn(model.history, current_stamp, heat_kw, steps)]
                if heat_kw > 0
                else [0.0] * (steps + 1)
            )
        heat_forecast = {start + i * QUARTER: kw for i, kw in enumerate(curve)}
        baseline = median(model.whole_house) if model.whole_house else self.latest_kw
        if baseline is None:
            return PowerForecasts({}, heat_forecast)

        deviation = self._deviation(
            current, slot_at, workday_at, use_weather=use_weather
        )
        result: PowerForecast = {}
        reduction = load_reduction(
            model.history, current_stamp, curve, model.heat_response, steps
        )
        current_covered = (
            self._seen is not None
            and quarter_start(self._seen) == current
            and self._seen <= now
            and bool(self._quarter.covered)
        )
        while start < end:
            if start == current and current_covered:
                kw = self._quarter.weighted / self._quarter.covered.total_seconds()
            else:
                kw = model.predict(
                    self.zone,
                    start,
                    workday_at(start),
                    baseline,
                    weather(start + QUARTER / 2) if weather else None,
                    reduction.get(start.timestamp(), 0.0),
                )
            result[start] = max(0.0, kw)
            start += QUARTER
        return PowerForecasts(result, heat_forecast, deviation)


def _routine_power(rows: list[WeightedSample]) -> tuple[float, float]:
    total_weight = demand = other_demand = 0.0
    for weight, kw, _, other_kw in rows:
        total_weight += weight
        demand += weight * kw
        other_demand += weight * other_kw
    return demand / total_weight, other_demand / total_weight


def _fit_weather(rows: list[TrainingSample]) -> tuple[list[float], float, float] | None:
    if len(rows) < 8:
        return None
    group_ids, weights, kw, temperature, sunshine = np.asarray(rows, dtype=np.float64).T
    groups = group_ids.astype(int)
    size = int(groups.max()) + 1
    scale = np.sqrt(weights)

    def centered(values: NDArray[np.float64]) -> NDArray[np.float64]:
        valid = np.isfinite(values)
        known = groups[valid]
        counts = np.bincount(known, weights=weights[valid], minlength=size)
        sums = np.bincount(
            known, weights=weights[valid] * values[valid], minlength=size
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
    for weight, _, (observed_temp, observed_sun), _ in recent:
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
