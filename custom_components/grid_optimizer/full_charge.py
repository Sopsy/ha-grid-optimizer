"""Track full charges and low-cell discharge floors independently of planning."""

import logging
from datetime import datetime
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
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DEFAULT_LOW_CELL_VOLTAGE, DOMAIN
from .forecast import number, timestamp

_LOGGER = logging.getLogger(__name__)


class FullChargeStorage(TypedDict):
    """Saved observations for one battery SOC sensor."""

    source: str
    first_seen: str
    last_full: str | None
    at_full: bool
    low_cell_floor: NotRequired[float]
    cell_trip_captured: NotRequired[bool]


def full_charge_store(hass: HomeAssistant, entry_id: str) -> Store[FullChargeStorage]:
    """Return the Home Assistant store for full-charge tracking."""
    return Store(hass, 1, f"{DOMAIN}.full_charge.{entry_id}", atomic_writes=True)


class FullChargeTracker[RuntimeDataT]:
    """Latch the reported SOC at a low-cell trip until a measured full charge."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry[RuntimeDataT],
        source: str,
        cell_source: str | None = None,
        cell_threshold: float = DEFAULT_LOW_CELL_VOLTAGE,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._source = source
        self._cell_source = cell_source
        self._cell_threshold = cell_threshold
        self._store = full_charge_store(hass, entry.entry_id)
        self.signal = self._store.key
        self._first_seen: datetime | None = None
        self.last_full: datetime | None = None
        self._at_full = False
        self._soc: float | None = None
        self.cell_low: bool | None = False if cell_source is None else None
        self.low_cell_floor = 0.0
        self._cell_trip_captured = False

    async def async_setup(self) -> None:
        """Restore observations and watch battery inputs before the first plan."""
        try:
            stored = await self._store.async_load()
            if stored is not None and stored["source"] == self._source:
                first = timestamp(stored["first_seen"])
                last = timestamp(value) if (value := stored["last_full"]) else None
                floor = number(stored.get("low_cell_floor", 0))
                if not 0 <= floor <= 100:
                    raise ValueError("Invalid stored low-cell discharge floor")
                self._at_full = stored["at_full"]
                self._first_seen, self.last_full = first, last
                self.low_cell_floor = floor
                self._cell_trip_captured = stored.get("cell_trip_captured", False)
        except HomeAssistantError, OSError, KeyError, TypeError, ValueError:
            _LOGGER.warning(
                "Could not restore battery full-charge history", exc_info=True
            )

        entities = [self._source]
        if self._cell_source is not None:
            entities.append(self._cell_source)
            self.cell_low = self._is_cell_low(self._hass.states.get(self._cell_source))
        self._entry.async_on_unload(
            async_track_state_change_event(self._hass, entities, self._async_changed)
        )
        self._soc = self._read_soc(self._hass.states.get(self._source))
        self._async_observe()

    def due(self, now: datetime, interval_days: int) -> bool:
        """Use the first valid reading as the baseline if full is still unknown."""
        since = self.last_full or self._first_seen
        return (
            interval_days > 0
            and not self._at_full
            and since is not None
            and (now - since).days >= interval_days
        )

    @callback
    def _async_changed(self, event: Event[EventStateChangedData]) -> None:
        state = event.data["new_state"]
        if event.data["entity_id"] == self._source:
            self._soc = self._read_soc(state)
            self._async_observe()
        elif (cell_low := self._is_cell_low(state)) != self.cell_low:
            self.cell_low = cell_low
            self._async_observe(cell_changed=True)

    @staticmethod
    def _read_soc(state: State | None) -> float | None:
        if state is None:
            return None
        try:
            soc = number(state.state)
        except ValueError:
            return None
        return soc if 0 <= soc <= 100 else None

    def _is_cell_low(self, state: State | None) -> bool | None:
        if state is None:
            return None
        try:
            volts = number(state.state)
        except ValueError:
            return None
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit == UnitOfElectricPotential.MILLIVOLT:
            volts /= 1000
        elif unit != UnitOfElectricPotential.VOLT:
            return None
        return volts <= self._cell_threshold if volts > 0 else None

    @callback
    def _async_observe(self, *, cell_changed: bool = False) -> None:
        previous = (self._first_seen, self._at_full, self._cell_trip_captured)
        readings = (self.last_full, self.low_cell_floor)
        soc = self._soc
        if self.cell_low is False:
            self._cell_trip_captured = False
        elif self.cell_low is True and soc is not None and not self._cell_trip_captured:
            self.low_cell_floor = max(self.low_cell_floor, soc)
            self._cell_trip_captured = True

        if soc is not None:
            if self._first_seen is None:
                self._first_seen = dt_util.utcnow()
            if soc < 100:
                self._at_full = False
            elif not self._at_full and self.cell_low is not None:
                self._at_full = True
                if not self.cell_low:
                    self.last_full = dt_util.utcnow()
                    self.low_cell_floor = 0.0

        readings_changed = readings != (self.last_full, self.low_cell_floor)
        if cell_changed or readings_changed:
            async_dispatcher_send(self._hass, self.signal)
        if self._first_seen is None or (
            not readings_changed
            and previous == (self._first_seen, self._at_full, self._cell_trip_captured)
        ):
            return
        self._entry.async_create_task(
            self._hass,
            self._store.async_save(
                {
                    "source": self._source,
                    "first_seen": self._first_seen.isoformat(),
                    "last_full": self.last_full.isoformat() if self.last_full else None,
                    "at_full": self._at_full,
                    "low_cell_floor": self.low_cell_floor,
                    "cell_trip_captured": self._cell_trip_captured,
                }
            ),
            "Save battery observations",
            eager_start=True,
        )
