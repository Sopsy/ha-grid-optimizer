"""Estimate daily and monthly energy bill savings from meter readings."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, time
from functools import partial
from typing import TypedDict

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import GRID_METERS, entry_settings
from .forecast import PricedInterval, number
from .load import QUARTER, LoadSample, QuarterEnergy, quarter_start
from .meter import async_track_meter, energy_kwh
from .storage import DelayedStore

_LOGGER = logging.getLogger(__name__)
_QUARTER_HOURS = QUARTER.total_seconds() / 3600

type Costs = tuple[float, float, float]  # Grid-only, imports, export revenue.


class SavingsStorage(TypedDict):
    """Settled quarter-hour costs and the sources that produced them."""

    sources: Sequence[object]
    quarters: Sequence[tuple[float, Costs]]


@dataclass(frozen=True, slots=True)
class Savings:
    """Variable energy charges accumulated since the start of a local period."""

    period_start: datetime | None = None
    covered_hours: float = 0.0
    grid_only_cost: float = 0.0
    import_cost: float = 0.0
    export_revenue: float = 0.0
    ready: bool = False

    @property
    def total(self) -> float | None:
        """Return accumulated savings when the grid energy meters are ready."""
        if not self.ready:
            return None
        return self.grid_only_cost - self.import_cost + self.export_revenue


class SavingsTracker[RuntimeDataT]:
    """Match completed meter quarters with measured load and published prices."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry[RuntimeDataT]) -> None:
        settings = entry_settings(entry)
        self._hass = hass
        self._entry = entry
        self._store = DelayedStore(hass, entry, "savings", self._storage_data)
        self.signal = self._store.signal
        self._meter_entities = tuple(str(settings[key]) for key in GRID_METERS)
        self._sources: tuple[object, ...] = (
            *(
                settings[key]
                for key in (*GRID_METERS, "load", "nordpool_entry", "area")
            ),
            bool(settings.get("invert_load", False)),
        )
        self._meters = {key: QuarterEnergy() for key in GRID_METERS}
        self._pending: dict[str, dict[float, float]] = {key: {} for key in GRID_METERS}
        self._prices: dict[float, PricedInterval] = {}
        self._quarters: dict[float, Costs] = {}
        self._bounds: tuple[float, datetime, datetime] | None = None
        self.daily = Savings()
        self.monthly = Savings()

    async def async_load(self) -> None:
        """Restore settled costs without ever bridging a gap in meter readings."""
        try:
            stored = await self._store.async_load()
            if stored is not None and tuple(stored["sources"]) == self._sources:
                self._quarters = {
                    number(at): (number(baseline), number(imported), number(exported))
                    for at, (baseline, imported, exported) in stored["quarters"]
                }
        except HomeAssistantError, OSError, KeyError, TypeError, ValueError:
            _LOGGER.warning("Could not restore grid savings history", exc_info=True)
        for key, entity in zip(GRID_METERS, self._meter_entities, strict=True):
            async_track_meter(
                self._hass, self._entry, entity, energy_kwh, partial(self._observe, key)
            )

    def _storage_data(self) -> SavingsStorage:
        return {
            "sources": self._sources,
            "quarters": list(self._quarters.items()),
        }

    def _meters_ready(self) -> bool:
        return all(
            energy_kwh(self._hass.states.get(entity)) is not None
            for entity in self._meter_entities
        )

    def _observe(
        self,
        key: str,
        at: datetime,
        kwh: float | None,
        _previous_report: datetime | None,
    ) -> None:
        """Collect a meter report without requesting a solve."""
        self._pending[key].update(self._meters[key].observe(at, kwh))
        ready = self._meters_ready()
        if self._bounds is not None and ready != self.daily.ready:
            _, day_start, month_start = self._bounds
            self._publish(day_start, month_start, ready)

    @callback
    def async_update(
        self,
        now: datetime,
        load: Sequence[LoadSample],
        prices: Sequence[PricedInterval],
    ) -> None:
        """Settle recent quarters and publish daily and monthly totals."""
        end = quarter_start(now)
        stamp = end.timestamp()
        zone = dt_util.get_default_time_zone()
        local_date = now.astimezone(zone).date()
        day_start = datetime.combine(local_date, time.min, zone)
        month_start = datetime.combine(local_date.replace(day=1), time.min, zone)
        bounds = (stamp, day_start, month_start)
        oldest_pending = end - 4 * QUARTER
        cutoff = oldest_pending.timestamp()
        self._prices = {at: price for at, price in self._prices.items() if at >= cutoff}
        for interval in prices:
            if interval.start >= end + QUARTER:
                break
            start = max(quarter_start(interval.start), oldest_pending)
            while start <= end and start + QUARTER <= interval.end:
                if start >= interval.start:
                    self._prices[start.timestamp()] = interval
                start += QUARTER

        imports, exports = (self._pending[key] for key in GRID_METERS)
        changed = False
        for at, load_kw, *_ in reversed(load):
            if at < cutoff:
                break
            if (
                at < stamp
                and at not in self._quarters
                and at in imports
                and at in exports
                and (price := self._prices.get(at)) is not None
            ):
                self._quarters[at] = (
                    load_kw * _QUARTER_HOURS * price.buy,
                    imports[at] * price.buy,
                    exports[at] * price.sell,
                )
                changed = True
        for key in GRID_METERS:
            self._pending[key] = {
                at: kwh for at, kwh in self._pending[key].items() if at >= cutoff
            }
        ready = self._meters_ready()
        if bounds != self._bounds:
            month_cutoff = month_start.timestamp()
            expired = [at for at in self._quarters if not month_cutoff <= at < stamp]
            for at in expired:
                del self._quarters[at]
            changed |= bool(expired)
        elif not changed and ready == self.daily.ready:
            return
        if changed:
            self._store.schedule()
        self._bounds = bounds
        self._publish(day_start, month_start, ready)

    @callback
    def _publish(self, day_start: datetime, month_start: datetime, ready: bool) -> None:
        daily = self._period(day_start, ready)
        monthly = self._period(month_start, ready)
        if (daily, monthly) != (self.daily, self.monthly):
            self.daily = daily
            self.monthly = monthly
            async_dispatcher_send(self._hass, self.signal)

    def _period(self, start: datetime, ready: bool) -> Savings:
        cutoff = start.timestamp()
        rows = [q for at, q in self._quarters.items() if at >= cutoff]
        return Savings(
            start,
            len(rows) * _QUARTER_HOURS,
            sum(q[0] for q in rows),
            sum(q[1] for q in rows),
            sum(q[2] for q in rows),
            ready,
        )
