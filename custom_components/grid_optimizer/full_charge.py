"""Track full charges and low-cell discharge floors independently of planning."""

import logging
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from statistics import median
from typing import NotRequired, TypedDict

from homeassistant.config_entries import ConfigEntry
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

from .const import entry_settings
from .forecast import number, timestamp
from .meter import async_track_meter, power_kw, sensor_number, voltage_volts
from .optimizer import SocScale
from .storage import DelayedStore
from .voltage import MAX_READING_AGE, BatteryState, VoltageCalibrator

_LOGGER = logging.getLogger(__name__)
_MAINTENANCE_WINDOW = timedelta(days=1)
_TOP_OFF_RETENTION = timedelta(days=730)
_DEFAULT_TOP_OFF_HOURS = 2.0
_DEFAULT_DRIFT_DAYS = 14.0
_FULL_CHARGE_COSTS = 5
# Share of the interval after a full charge before an early one is worth planning.
_EARLY_FULL_CHARGE_AGE = 0.25

# Completion time, days since the previous full charge, active hours, DC kWh.
type TopOffSample = tuple[datetime, float, float, float]


@dataclass(slots=True)
class _TopOffSession:
    started: datetime
    updated: datetime
    continuous: bool
    hours: float = 0.0
    progress_kwh: float = 0.0
    stopped: datetime | None = None

    def totals(self, at: datetime, kw: float | None) -> tuple[float, float]:
        """Extend the active hours and net kWh to a later time at the latest power."""
        if kw is None or abs(kw) <= 0.05:
            return self.hours, self.progress_kwh
        hours = max(0.0, (at - self.updated) / timedelta(hours=1))
        return (
            self.hours + (hours if kw > 0 else 0.0),
            max(0.0, self.progress_kwh + kw * hours),
        )


class FullChargeStorage(TypedDict):
    """Saved observations for one battery SOC sensor."""

    source: str
    last_full: str | None
    at_full: bool
    deadline: str | None
    low_cell_floor: float
    cell_trip_captured: bool
    top_off_scope: Sequence[object]
    partial_top_off_kwh: float
    top_off_sessions: Sequence[tuple[str, float, float, float]]
    full_charge_costs: NotRequired[Sequence[tuple[str, float]]]


class FullChargeTracker:
    """Latch the reported SOC at a low-cell trip until a measured full charge."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        settings = entry_settings(entry)
        self._hass = hass
        self._entry = entry
        self._source: str = settings["soc"]
        self._cell_source: str | None = settings.get("min_cell_voltage")
        self._cell_threshold: float = settings["low_cell_voltage"]
        self._power_source: str | None = settings.get("battery_power")
        self._invert_power = bool(settings.get("invert_battery_power", False))
        self._top_off_scope: tuple[object, ...] = (
            self._power_source,
            self._invert_power,
            settings["capacity"],
        )
        self._power_at: datetime | None = None
        self._power_kw: float | None = None
        self._top_off: _TopOffSession | None = None
        self._top_off_history: list[TopOffSample] = []
        self._partial_top_off_kwh = 0.0
        # Deadline and planned EUR cost of recent scheduled full charges.
        self._full_charge_costs: list[tuple[datetime, float]] = []
        self._store = DelayedStore(hass, entry, "full_charge", self._storage_data)
        self.signal = self._store.signal
        self.voltage = VoltageCalibrator(hass, entry, self._battery_state, self.signal)
        self.last_full: datetime | None = None
        self._deadline: datetime | None = None
        self._at_full = False
        self.soc: float | None = None
        self.cell_low: bool | None = None
        self.low_cell_floor = 0.0
        self._cell_trip_captured = False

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
                at_full, captured = stored["at_full"], stored["cell_trip_captured"]
                history: list[TopOffSample] = []
                partial_kwh = 0.0
                if tuple(stored["top_off_scope"]) == self._top_off_scope:
                    history = [
                        (timestamp(at), number(days), number(hours), number(kwh))
                        for at, days, hours, kwh in stored["top_off_sessions"]
                    ]
                    partial_kwh = number(stored["partial_top_off_kwh"])
                costs = [
                    (timestamp(at), max(0.0, number(eur)))
                    for at, eur in stored.get("full_charge_costs", ())
                ]
                self._at_full, self._cell_trip_captured = at_full, captured
                self.last_full, self._deadline, self.low_cell_floor = (
                    last,
                    deadline,
                    floor,
                )
                self._top_off_history, self._partial_top_off_kwh = history, partial_kwh
                self._full_charge_costs = costs[-_FULL_CHARGE_COSTS:]
        except HomeAssistantError, OSError, KeyError, TypeError, ValueError:
            _LOGGER.warning(
                "Could not restore battery full-charge history", exc_info=True
            )

        await self.voltage.async_setup()
        states = self._hass.states
        entities = [self._source]
        cell_low: bool | None = False
        if (cell_source := self._cell_source) is not None:
            entities.append(cell_source)
            cell_low = self._is_cell_low(states.get(cell_source))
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
        self._async_observe(
            dt_util.utcnow(), self._read_soc(states.get(self._source)), cell_low
        )

    def read_power(self, state: State | None) -> float | None:
        """Read battery power in kW, positive when charging."""
        return power_kw(state, signed=True, invert=self._invert_power)

    def _battery_state(self, at: datetime) -> BatteryState:
        return BatteryState(
            self.soc, self._fresh_power(at), self.last_full, self.low_cell_floor
        )

    def _drift_age(self, at: datetime) -> float | None:
        return (
            max(0.0, (at - self.last_full) / timedelta(days=1))
            if self.last_full
            else None
        )

    def _fresh_power(self, at: datetime) -> float | None:
        """Return the latest battery power, unless its report is stale."""
        if (
            self._power_at is None
            or not timedelta(0) <= at - self._power_at <= MAX_READING_AGE
        ):
            return None
        return self._power_kw

    def _advance_top_off(self, at: datetime) -> None:
        if (session := self._top_off) is None or at <= session.updated:
            return
        kw = self._fresh_power(at)
        if (kw is None or kw <= 0.05) and (
            session.stopped is None or at - session.stopped > timedelta(minutes=1)
        ):
            session.continuous = False
        hours, progress_kwh = session.totals(at, kw)
        if progress_kwh != session.progress_kwh:
            self._store.schedule()
        session.hours, session.progress_kwh, session.updated = hours, progress_kwh, at

    @callback
    def _observe_power(
        self, at: datetime, kw: float | None, _previous: datetime | None
    ) -> None:
        if self._power_at is not None and at < self._power_at:
            return
        self._advance_top_off(at)
        self._power_at, self._power_kw = at, kw
        if (session := self._top_off) is not None:
            if kw is None or kw < -0.05:
                session.continuous = False
                if kw is not None:
                    # Discharging may undo an unconfirmed top-off.
                    session.hours = 0.0
            elif kw <= 0.05:
                # The power and 100% SOC reports may arrive in either order.
                session.stopped = session.stopped or at
            elif session.stopped is not None:
                session.continuous = False
                session.stopped = None
        self.voltage.observe(at)

    def _drift(self, now: datetime) -> tuple[float | None, list[TopOffSample]]:
        """Return the age of the current cycle and the top-offs that are still valid."""
        session = self._top_off
        return self._drift_age(session.started if session else now), [
            sample
            for sample in self._top_off_history
            if now - sample[0] <= _TOP_OFF_RETENTION
        ]

    @callback
    def top_off_hours(self, now: datetime) -> float | None:
        """Estimate remaining active charge time at the top of a maintenance cycle."""
        if self._power_source is None:
            return None
        age, history = self._drift(now)
        if age is None or not history:
            estimated = _DEFAULT_TOP_OFF_HOURS * (
                1 if age is None else age / _DEFAULT_DRIFT_DAYS
            )
        else:
            estimated = 1.2 * _estimate_top_off(
                age, [(days, hours) for _, days, hours, _ in history]
            )
        if (session := self._top_off) is None or not estimated:
            return estimated
        # A slow session must not shrink back to a nominal 1% refill.
        return max(0.25, estimated - session.totals(now, self._fresh_power(now))[0])

    @callback
    def top_off_kwh(self, now: datetime) -> float | None:
        """Estimate the stored energy missing at reported 99%, before live progress."""
        age, history = self._drift(now)
        if age is None or not history:
            return None
        estimated = _estimate_top_off(age, [(days, kwh) for _, days, _, kwh in history])
        return max(0.0, estimated - self._partial_top_off_kwh)

    @property
    def reported_empty(self) -> float:
        """Return the reported SOC at which the battery is treated as empty."""
        return max(self.low_cell_floor, self.voltage.profile.empty_floor)

    @callback
    def soc_scale(
        self, now: datetime, capacity: float | None, minimum_soc: float
    ) -> SocScale | None:
        """Map reported SOC to stored energy, or None while an input is unreadable."""
        if not self.floor_ready:
            return None
        soc, session = self.soc, self._top_off
        scale = SocScale(self.reported_empty)
        if (kwh := self.top_off_kwh(now)) is not None:
            if capacity is None:
                return None
            scale = scale.with_top_off(capacity, kwh, minimum_soc)
            if scale.anchor and session is not None and soc is not None and soc < 100:
                # Count the charge measured since the battery started reporting 99%,
                # as the reading may stay put or creep up while the deficit refills.
                progress = session.totals(now, self._fresh_power(now))[1]
                stored = min(
                    SocScale(scale.reported_empty).to_stored(soc),
                    scale.to_stored(99) + 100 * progress / capacity,
                )
                scale = replace(scale, anchor=(soc, stored))
        return self.voltage.profile.calibrate(scale, soc, minimum_soc)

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
        if self.soc is None or self._at_full:
            return None
        if self._deadline is None:
            self._deadline = now + _MAINTENANCE_WINDOW
            self._store.schedule()
        return self._deadline

    @callback
    def async_record_full_charge_cost(self, deadline: datetime, eur: float) -> None:
        """Learn the planned extra cost of a scheduled full charge, once per deadline."""
        costs = self._full_charge_costs
        if deadline != self._deadline or (costs and costs[-1][0] == deadline):
            return
        self._full_charge_costs = [
            *costs[-(_FULL_CHARGE_COSTS - 1) :],
            (deadline, max(0.0, eur)),
        ]
        self._store.schedule()

    @callback
    def full_charge_credit(self, now: datetime, interval_days: int) -> float | None:
        """Return the EUR an early full charge may cost, or None if it isn't sought.

        Finishing early postpones the next scheduled full charge by the elapsed part
        of the interval, so that share of its learned cost is what it is worth.
        """
        if interval_days <= 0 or self.last_full is None or self._deadline is not None:
            return None
        share = (now - self.last_full) / timedelta(days=interval_days)
        if share < _EARLY_FULL_CHARGE_AGE:
            return None
        costs = [eur for _, eur in self._full_charge_costs]
        # Without a measurement, only take a full charge that costs nothing extra.
        return (median(costs) if costs else 0.0) * min(1.0, share)

    @callback
    def _async_changed(self, event: Event[EventStateChangedData]) -> None:
        state = event.data["new_state"]
        at = state.last_updated if state else event.time_fired
        if event.data["entity_id"] == self._source:
            self._async_observe(at, self._read_soc(state), self.cell_low)
        elif (cell_low := self._is_cell_low(state)) != self.cell_low:
            self._async_observe(at, self.soc, cell_low)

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

    def _is_cell_low(self, state: State | None) -> bool | None:
        volts = voltage_volts(state)
        return volts <= self._cell_threshold if volts is not None else None

    def _persisted(self) -> tuple[object, ...]:
        return (
            self.last_full,
            self._at_full,
            self.low_cell_floor,
            self._cell_trip_captured,
            self._partial_top_off_kwh,
        )

    @callback
    def _async_observe(
        self, at: datetime, soc: float | None, cell_low: bool | None
    ) -> None:
        saved, ready = self._persisted(), self.floor_ready
        previous_soc, self.soc, self.cell_low = self.soc, soc, cell_low
        self._advance_top_off(at)
        session = self._top_off
        if (
            session is None
            and self._power_source
            and soc is not None
            and 99 <= soc < 100
        ):
            kw = self._fresh_power(at)
            session = self._top_off = _TopOffSession(
                at,
                at,
                continuous=previous_soc is not None
                and previous_soc < 99
                and self._partial_top_off_kwh == 0
                and kw is not None
                and kw > 0.05,
            )
        if cell_low is False:
            self._cell_trip_captured = False
        elif cell_low and soc is not None and not self._cell_trip_captured:
            self.low_cell_floor = max(self.low_cell_floor, soc)
            self._cell_trip_captured = True

        if soc is not None and soc < 100:
            self._at_full = False
        elif soc == 100 and not self._at_full and cell_low is not None:
            self._at_full = True
            if not cell_low:
                if session and session.continuous and session.hours > 0:
                    days = self._drift_age(session.started)
                    self._top_off_history = [
                        sample
                        for sample in self._top_off_history
                        if at - sample[0] <= _TOP_OFF_RETENTION
                    ]
                    self._top_off_history.append(
                        (
                            at,
                            _DEFAULT_DRIFT_DAYS if days is None else days,
                            session.hours,
                            session.progress_kwh,
                        )
                    )
                self.last_full = dt_util.utcnow()
                self._deadline = None
                self.low_cell_floor = 0.0
                self._partial_top_off_kwh = 0.0
                self.voltage.reset()

        if session is not None:
            if soc is None:
                session.continuous = False
            elif soc < 99:
                self._partial_top_off_kwh += session.progress_kwh
                self._top_off = None
            elif self._at_full:
                self._top_off = None
        self.voltage.observe(at)

        changed = saved != self._persisted()
        if changed:
            self._store.schedule()
        if changed or ready != self.floor_ready:
            async_dispatcher_send(self._hass, self.signal)

    def _storage_data(self) -> FullChargeStorage:
        # A restart interrupts an active top-off, so save its progress as partial credit.
        active_kwh = self._top_off.progress_kwh if self._top_off else 0.0
        return {
            "source": self._source,
            "last_full": self.last_full.isoformat() if self.last_full else None,
            "at_full": self._at_full,
            "deadline": self._deadline.isoformat() if self._deadline else None,
            "low_cell_floor": self.low_cell_floor,
            "cell_trip_captured": self._cell_trip_captured,
            "top_off_scope": self._top_off_scope,
            "partial_top_off_kwh": self._partial_top_off_kwh + active_kwh,
            "top_off_sessions": [
                (at.isoformat(), days, hours, kwh)
                for at, days, hours, kwh in self._top_off_history
            ],
            "full_charge_costs": [
                (at.isoformat(), eur) for at, eur in self._full_charge_costs
            ],
        }


def _estimate_top_off(age: float, observed: list[tuple[float, float]]) -> float:
    """Interpolate between typical observations by drift age, anchored at zero."""
    if age <= 0:
        return 0.0
    by_day: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for days, value in observed:
        by_day[round(days)].append((days, value))
    previous_days = previous_value = 0.0
    for day in sorted(by_day):
        days = median(days for days, _ in by_day[day])
        value = median(value for _, value in by_day[day])
        if age <= days:
            fraction = (age - previous_days) / (days - previous_days)
            return previous_value + fraction * (value - previous_value)
        previous_days, previous_value = days, value
    # Beyond the observed ages, hold the last experience rather than extrapolate.
    return previous_value
