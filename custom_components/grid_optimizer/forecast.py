"""Combine market intervals, solar and load into a contiguous set of solver slots."""

from collections import deque
from collections.abc import Buffer
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from math import isfinite
from typing import SupportsFloat, SupportsIndex, cast

from .load import QUARTER, PowerForecast, average_load, quarter_start
from .optimizer import Slot

type Workdays = tuple[tuple[datetime, datetime], ...] | None

_PV_WINDOW = timedelta(minutes=1)
_PV_MAX_AGE = timedelta(minutes=2)


class LiveAverage:
    """Time-weight live readings, retaining gaps and a bounded change history."""

    def __init__(
        self, retention: timedelta = _PV_WINDOW, max_age: timedelta = _PV_MAX_AGE
    ) -> None:
        self._retention = retention
        self._max_age = max_age
        self._samples: deque[tuple[datetime, float | None]] = deque()

    def observe(
        self, at: datetime, value: float | None, previous_report: datetime | None
    ) -> None:
        """Record a reading without planning or persisting it."""
        if (
            previous_report is None
            or previous_report > at
            or (self._samples and at < self._samples[-1][0])
        ):
            self._samples.clear()
        elif self._samples and at - previous_report > self._max_age:
            gap = max(self._samples[-1][0], previous_report + self._max_age)
            self._samples.append((gap, None))
        if not self._samples or self._samples[-1][1] != value:
            self._samples.append((at, value))
        while len(self._samples) > 1 and self._samples[1][0] <= at - self._retention:
            self._samples.popleft()

    def average(
        self,
        end: datetime,
        reported_at: datetime | None,
        window: timedelta = _PV_WINDOW,
    ) -> float | None:
        """Use only fresh data with a complete averaging window."""
        if reported_at is None or end - reported_at > self._max_age:
            return None
        start = cursor = end - window
        value = None
        total = 0.0
        for at, next_value in self._samples:
            if at <= start:
                value = next_value
                continue
            if at >= end:
                break
            if value is None:
                return None
            total += (at - cursor).total_seconds() * value
            cursor, value = at, next_value
        if value is None:
            return None
        return (total + (end - cursor).total_seconds() * value) / window.total_seconds()


def is_workday(at: datetime, zone: tzinfo, workdays: Workdays) -> bool:
    """Use the same workday definition for tariffs and household demand."""
    if workdays is None:
        return at.astimezone(zone).weekday() < 5
    return any(begin <= at < end for begin, end in workdays)


def number(value: object) -> float:
    """Parse a finite sensor or service value."""
    # Let float validate raw input, including objects that implement numeric protocols.
    result = float(cast("str | Buffer | SupportsFloat | SupportsIndex", value))
    if not isfinite(result):
        raise ValueError(f"Not a finite number: {value}")
    return result


def timestamp(value: str | datetime, local: tzinfo | None = None) -> datetime:
    """Normalize timestamps to UTC, using local time for date-only values."""
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(parsed, datetime):
        raise ValueError("Expected a timestamp")
    if parsed.tzinfo is None:
        if local is None:
            raise ValueError("Forecast timestamps must include an offset")
        parsed = parsed.replace(tzinfo=local)
    return parsed.astimezone(UTC)


@dataclass(frozen=True, slots=True, order=True)
class Price:
    """A Nord Pool delivery interval with raw spot price in EUR/kWh."""

    start: datetime
    end: datetime
    spot: float


@dataclass(frozen=True, slots=True)
class PricedInterval(Price):
    """Market interval with the configured import and export tariffs applied."""

    before_vat: float
    buy: float
    sell: float


@dataclass(frozen=True, slots=True)
class Tariff:
    """Import costs excluding VAT, and the per-kWh export fee."""

    buy_fee: float
    tax: float
    day_transfer: float
    night_transfer: float
    vat_percent: float
    sell_fee: float

    def price(self, interval: Price, daytime: bool) -> PricedInterval:
        """Calculate the import subtotal, import total, and net export price."""
        transfer = self.day_transfer if daytime else self.night_transfer
        subtotal = interval.spot + self.buy_fee + self.tax + transfer
        return PricedInterval(
            interval.start,
            interval.end,
            interval.spot,
            subtotal,
            subtotal * (1 + self.vat_percent / 100),
            interval.spot - self.sell_fee,
        )


def price_intervals(
    prices: list[Price],
    zone: tzinfo,
    tariff: Tariff,
    workdays: Workdays,
) -> tuple[PricedInterval, ...]:
    """Apply the same tariffs to past and future published intervals."""
    result = []
    for price in sorted(set(prices)):
        local = price.start.astimezone(zone)
        daytime = 7 <= local.hour < 22 and is_workday(price.start, zone, workdays)
        result.append(tariff.price(price, daytime))
    return tuple(result)


def build_slots(
    prices: tuple[PricedInterval, ...],
    now: datetime,
    load: PowerForecast,
    inverter_kw: float,
    solar: list[tuple[datetime, float]],
    *,
    live_pv_kw: float | None = None,
) -> tuple[Slot, ...]:
    """Clip the current interval, and stop before a gap or overlap in prices."""
    pv_spans = [
        (start, min(end, start + timedelta(hours=1)), kw)
        for (start, kw), (end, _) in zip(
            solar, [*solar[1:], (datetime.max.replace(tzinfo=UTC), 0)]
        )
    ]
    slots = []
    cursor = now
    for price in prices:
        if price.end <= now:
            continue
        start = max(price.start, now)
        if start != cursor:
            break
        seconds = (price.end - start).total_seconds()
        pv = clipping = 0.0
        forecast_start = start
        if start == now and live_pv_kw is not None:
            forecast_start = min(price.end, quarter_start(now) + QUARTER)
            live_seconds = (forecast_start - start).total_seconds()
            pv = live_pv_kw * live_seconds
            clipping = max(0, live_pv_kw - inverter_kw) * live_seconds
        for begin, end, kw in pv_spans:
            overlap = (min(price.end, end) - max(forecast_start, begin)).total_seconds()
            if overlap > 0:
                pv += kw * overlap
                clipping += max(0, kw - inverter_kw) * overlap
        slots.append(
            Slot(
                start,
                price.end,
                price.buy,
                price.sell,
                average_load(load, start, price.end),
                pv / seconds,
                clipping / seconds,
            )
        )
        cursor = price.end
    return tuple(slots)
