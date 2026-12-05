"""Track full charges and low-cell discharge floors independently of planning."""

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median
from typing import NotRequired, TypedDict

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, UnitOfElectricPotential
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import ElectricPotentialConverter

from .const import DEFAULT_LOW_CELL_VOLTAGE, entry_settings
from .forecast import number, timestamp
from .meter import async_track_meter, power_kw, sensor_number
from .storage import DelayedStore

_LOGGER = logging.getLogger(__name__)
_MAINTENANCE_WINDOW = timedelta(days=1)
_POWER_FRESHNESS = timedelta(minutes=5)
_TOP_OFF_RETENTION = timedelta(days=730)
_DEFAULT_TOP_OFF_HOURS = 2.0
_DEFAULT_DRIFT_DAYS = 14

type TopOffSample = tuple[
    datetime, float | None, float
]  # Completion, age, charge hours.


@dataclass(slots=True)
class _TopOffSession:
    started: datetime
    updated: datetime
    continuous: bool
    hours: float = 0
    stopped: datetime | None = None


class FullChargeStorage(TypedDict):
    """Saved observations for one battery SOC sensor."""

    source: str
    last_full: str | None
    at_full: bool
    deadline: str | None
    low_cell_floor: float
    cell_trip_captured: bool
    power_source: NotRequired[str | None]
    invert_power: NotRequired[bool]
    top_off_sessions: NotRequired[list[tuple[str, float | None, float]]]


class FullChargeTracker[RuntimeDataT]:
    """Latch the reported SOC at a low-cell trip until a measured full charge."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry[RuntimeDataT]) -> None:
        settings = entry_settings(entry)
        self._hass = hass
        self._entry = entry
        self._source: str = settings["soc"]
        self._cell_source: str | None = settings.get("min_cell_voltage")
        self._cell_threshold: float = settings.get(
            "low_cell_voltage", DEFAULT_LOW_CELL_VOLTAGE
        )
        self._power_source: str | None = settings.get("battery_power")
        self._invert_power = bool(settings.get("invert_battery_power", False))
        self._charging_at: datetime | None = None
        self._top_off: _TopOffSession | None = None
        self._top_off_history: list[TopOffSample] = []
        self._store = DelayedStore(
            hass, entry, "full_charge", self._storage_data, delay=0
        )
        self.signal = self._store.signal
        self.last_full: datetime | None = None
        self._deadline: datetime | None = None
        self._at_full = False
        self._soc: float | None = None
        self.cell_low: bool | None = False if self._cell_source is None else None
        self.low_cell_floor = 0.0
        self._cell_trip_captured = False
        self._published: tuple[datetime | None, float | None] = (
            None,
            0.0 if self._cell_source is None else None,
        )

    async def async_setup(self) -> None:
        """Restore observations and watch battery inputs before the first plan."""
        try:
            stored = await self._store.async_load()
            if stored is not None and stored["source"] == self._source:
                last = timestamp(v) if (v := stored["last_full"]) else None
                deadline = timestamp(v) if (v := stored["deadline"]) else None
                floor = number(stored["low_cell_floor"])
                if not 0 <= floor <= 100:
                    raise ValueError("Invalid stored low-cell discharge floor")
                self._at_full = stored["at_full"]
                self.last_full, self._deadline = last, deadline
                self.low_cell_floor = floor
                self._cell_trip_captured = stored["cell_trip_captured"]
                if (
                    self._power_source
                    and stored.get("power_source") == self._power_source
                    and stored.get("invert_power", False) == self._invert_power
                ):
                    self._top_off_history = [
                        (
                            timestamp(at),
                            None if age is None else number(age),
                            number(hours),
                        )
                        for at, age, hours in stored.get("top_off_sessions", [])
                    ]
        except HomeAssistantError, OSError, KeyError, TypeError, ValueError:
            _LOGGER.warning(
                "Could not restore battery full-charge history", exc_info=True
            )

        entities = [self._source]
        if (cell_source := self._cell_source) is not None:
            entities.append(cell_source)
            self.cell_low = self._is_cell_low(self._hass.states.get(cell_source))
        self._entry.async_on_unload(
            async_track_state_change_event(self._hass, entities, self._async_changed)
        )
        if self._power_source:
            async_track_meter(
                self._hass,
                self._entry,
                self._power_source,
                self.read_power,
                self._observe_power,
            )
        self._soc = self._read_soc(self._hass.states.get(self._source))
        self._async_observe(dt_util.utcnow())

    def read_power(self, state: State | None) -> float | None:
        """Read battery power in kW, positive when charging."""
        return power_kw(state, signed=True, invert=self._invert_power)

    def _drift_age(self, at: datetime) -> float | None:
        return (
            max(0, (at - self.last_full) / timedelta(days=1))
            if self.last_full
            else None
        )

    def _charging(self, at: datetime) -> bool:
        return (
            self._charging_at is not None
            and timedelta(0) <= at - self._charging_at <= _POWER_FRESHNESS
        )

    def _advance_top_off(self, at: datetime) -> None:
        if (session := self._top_off) is not None and at > session.updated:
            if self._charging(at):
                session.hours += (at - session.updated) / timedelta(hours=1)
            elif session.stopped is None or at - session.stopped > timedelta(minutes=1):
                session.continuous = False
            session.updated = at

    @callback
    def _observe_power(
        self, at: datetime, kw: float | None, _previous: datetime | None
    ) -> None:
        self._advance_top_off(at)
        self._charging_at = at if kw is not None and kw > 0.05 else None
        if (session := self._top_off) is not None:
            if kw is None or kw < -0.05:
                session.continuous = False
                if kw is not None:
                    # Discharging may undo an unconfirmed top-off.
                    session.hours = 0
            elif self._charging_at is None:
                # The power and 100% SOC reports may arrive in either order.
                session.stopped = session.stopped or at
            elif session.stopped is not None:
                session.continuous = False
                session.stopped = None

    @callback
    def top_off_hours(self, now: datetime) -> float | None:
        """Estimate remaining active charge time at the top of a maintenance cycle."""
        if self._power_source is None:
            return None
        self._advance_top_off(now)
        session = self._top_off
        age = self._drift_age(session.started if session else now)
        self._prune_top_off_history(now)
        estimated = self._estimate_top_off(age)
        # A slow session must not shrink back to a nominal 1% refill.
        return (
            max(0.25, estimated - session.hours) if session and estimated else estimated
        )

    def _prune_top_off_history(self, now: datetime) -> None:
        self._top_off_history = [
            (at, age, hours)
            for at, age, hours in self._top_off_history
            if now - _TOP_OFF_RETENTION <= at <= now and hours > 0
        ]

    def _estimate_top_off(self, age: float | None) -> float:
        if age == 0:
            return 0.0
        if not self._top_off_history:
            return _DEFAULT_TOP_OFF_HOURS * (
                1 if age is None else age / _DEFAULT_DRIFT_DAYS
            )

        if age is not None:
            by_day: dict[int, list[tuple[float, float]]] = defaultdict(list)
            for _, days, hours in self._top_off_history:
                if days is not None and days > 0:
                    by_day[round(days)].append((days, hours))
            # Interpolate between observed daily medians, anchored at zero drift.
            prev_days = prev_hours = 0.0
            for day in sorted(by_day):
                samples = by_day[day]
                days = median(days for days, _ in samples)
                hours = median(hours for _, hours in samples)
                if age <= days:
                    fraction = (age - prev_days) / (days - prev_days)
                    return 1.2 * (prev_hours + fraction * (hours - prev_hours))
                prev_days, prev_hours = days, hours

        # For unknown or longer intervals, use observed experience, not an extrapolated slope.
        return 1.2 * max(hours for _, _, hours in self._top_off_history)

    @callback
    def async_maintenance_deadline(
        self, now: datetime, interval_days: int
    ) -> datetime | None:
        """Latch a deadline on the first valid plan that needs a full charge."""
        if interval_days <= 0 or (
            self.last_full is not None and (now - self.last_full).days < interval_days
        ):
            if self._deadline is not None:
                self._deadline = None
                self._store.schedule()
            return None
        if self._soc is None or self._at_full:
            return None
        if self._deadline is None:
            self._deadline = now + _MAINTENANCE_WINDOW
            self._store.schedule()
        return self._deadline

    @callback
    def _async_changed(self, event: Event[EventStateChangedData]) -> None:
        state = event.data["new_state"]
        at = state.last_updated if state else event.time_fired
        if event.data["entity_id"] == self._source:
            previous_soc = self._soc
            self._soc = self._read_soc(state)
            self._async_observe(at, previous_soc=previous_soc)
        elif (cell_low := self._is_cell_low(state)) != self.cell_low:
            self.cell_low = cell_low
            self._async_observe(at)

    @property
    def floor_ready(self) -> bool:
        """Return whether any configured cell-voltage protection has a valid reading."""
        return self.cell_low is False or (
            self.cell_low is True and self._cell_trip_captured
        )

    @staticmethod
    def _read_soc(state: State | None) -> float | None:
        soc = sensor_number(state)
        return soc if soc is not None and 0 < soc <= 100 else None

    def read_soc(self) -> float | None:
        """Read the latest SOC without changing the observed charge history."""
        return self._read_soc(self._hass.states.get(self._source))

    def _is_cell_low(self, state: State | None) -> bool | None:
        if state is None or (value := sensor_number(state)) is None or value <= 0:
            return None
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit not in (
            UnitOfElectricPotential.VOLT,
            UnitOfElectricPotential.MILLIVOLT,
        ):
            return None
        volts = ElectricPotentialConverter.convert(
            value, unit, UnitOfElectricPotential.VOLT
        )
        return volts <= self._cell_threshold

    @callback
    def _async_observe(
        self, at: datetime, *, previous_soc: float | None = None
    ) -> None:
        previous = (self._at_full, self._cell_trip_captured)
        readings = (self.last_full, self.low_cell_floor)
        soc = self._soc
        self._advance_top_off(at)
        if (
            self._power_source
            and soc is not None
            and 99 <= soc < 100
            and self._top_off is None
        ):
            continuous = (
                previous_soc is not None and previous_soc < 99 and self._charging(at)
            )
            self._top_off = _TopOffSession(at, at, continuous)
        if self.cell_low is False:
            self._cell_trip_captured = False
        elif self.cell_low is True and soc is not None and not self._cell_trip_captured:
            self.low_cell_floor = max(self.low_cell_floor, soc)
            self._cell_trip_captured = True

        if soc is not None and soc < 100:
            self._at_full = False
        elif soc == 100 and not self._at_full and self.cell_low is not None:
            self._at_full = True
            if not self.cell_low:
                if (
                    (session := self._top_off)
                    and session.continuous
                    and session.hours > 0
                ):
                    self._top_off_history.append(
                        (at, self._drift_age(session.started), session.hours)
                    )
                    self._prune_top_off_history(at)
                self.last_full = dt_util.utcnow()
                self._deadline = None
                self.low_cell_floor = 0.0

        if soc is None or soc < 99 or self._at_full:
            self._top_off = None

        published = (
            self.last_full,
            self.low_cell_floor if self.floor_ready else None,
        )
        if published != self._published:
            self._published = published
            async_dispatcher_send(self._hass, self.signal)
        if readings != (self.last_full, self.low_cell_floor) or previous != (
            self._at_full,
            self._cell_trip_captured,
        ):
            self._store.schedule()

    def _storage_data(self) -> FullChargeStorage:
        return {
            "source": self._source,
            "last_full": self.last_full.isoformat() if self.last_full else None,
            "at_full": self._at_full,
            "deadline": self._deadline.isoformat() if self._deadline else None,
            "low_cell_floor": self.low_cell_floor,
            "cell_trip_captured": self._cell_trip_captured,
            "power_source": self._power_source,
            "invert_power": self._invert_power,
            "top_off_sessions": [
                (at.isoformat(), age, hours) for at, age, hours in self._top_off_history
            ],
        }
