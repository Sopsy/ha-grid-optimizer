"""Estimate average acquisition cost of energy in the battery."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TypedDict

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import entry_settings
from .forecast import PricedInterval, number
from .storage import DelayedStore

_LOGGER = logging.getLogger(__name__)
_MAX_GAP = timedelta(minutes=6)


@dataclass(frozen=True, slots=True)
class Inventory:
    """Use SOC points as weights; the battery capacity cancels in the average."""

    soc: float = 0
    priced_soc: float = 0
    average: float = 0  # EUR per stored DC kWh, excluding future discharge wear.

    def at_soc(self, soc: float, charge_cost: float | None) -> Inventory:
        """Remove energy at the average cost, or blend in newly priced charge."""
        if soc == 0:
            return Inventory()
        if soc <= self.soc:
            return Inventory(soc, soc * (self.priced_soc / self.soc), self.average)
        if charge_cost is None:
            return Inventory(soc, self.priced_soc, self.average)
        added = soc - self.soc
        priced = min(soc, self.priced_soc + added)
        return Inventory(
            soc, priced, self.average + (charge_cost - self.average) * added / priced
        )


class CostStorage(TypedDict):
    """Cost inventory and the source configuration that produced it."""

    scope: Sequence[object]
    inventory: tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class CostEstimate:
    """Published battery output cost and priced fraction."""

    value: float | None = None
    priced_fraction: float | None = None


def _buy_rate(
    start: datetime, end: datetime, prices: Sequence[PricedInterval]
) -> float | None:
    """Weight the all-in tariff across the measurement window, without gaps."""
    cursor = start
    cost = 0.0
    for price in prices:
        if price.end <= cursor:
            continue
        if price.start > cursor:
            return None
        stop = min(end, price.end)
        cost += (stop - cursor).total_seconds() * price.buy
        if stop == end:
            return cost / (end - start).total_seconds()
        cursor = stop
    return None


class BatteryCostTracker:
    """Track measured SOC changes independently of planned dispatch."""

    def __init__[RuntimeDataT](
        self, hass: HomeAssistant, entry: ConfigEntry[RuntimeDataT]
    ) -> None:
        """Store history per battery and measurement configuration."""
        settings = entry_settings(entry)
        pv_power = settings.get("pv_power")
        self._scope: tuple[object, ...] = (
            settings["soc"],
            settings["battery_power"],
            bool(settings.get("invert_battery_power", False)),
            pv_power,
            bool(settings.get("invert_pv_power", False)) if pv_power else False,
            settings["load"] if pv_power else None,
            bool(settings.get("invert_load", False)) if pv_power else False,
            round(number(settings["charge_efficiency"]), 6),
        )
        self._charge_efficiency = settings["charge_efficiency"] / 100
        self._discharge_efficiency = settings["discharge_efficiency"] / 100
        self._wear = settings["wear"]
        self._store = DelayedStore(hass, entry, "battery_cost", self._storage_data)
        self._inventory: Inventory | None = None
        self._at: datetime | None = None
        self.value: float | None = None
        self.priced_fraction: float | None = None

    @property
    def last_at(self) -> datetime | None:
        """Return the timestamp of the previous valid SOC observation."""
        return self._at

    async def async_load(self) -> None:
        """Restore the average, but do not price changes while offline."""
        try:
            if (stored := await self._store.async_load()) is not None and (
                tuple(stored["scope"]) == self._scope
            ):
                soc, priced, average = map(number, stored["inventory"])
                if not 0 <= priced <= soc <= 100:
                    raise ValueError("Invalid stored battery cost weights")
                self._inventory = Inventory(soc, priced, average)
        except HomeAssistantError, OSError, KeyError, TypeError, ValueError:
            _LOGGER.warning("Could not restore battery energy cost", exc_info=True)

    def _storage_data(self) -> CostStorage:
        assert self._inventory is not None
        i = self._inventory
        return {"scope": self._scope, "inventory": (i.soc, i.priced_soc, i.average)}

    def update(
        self,
        now: datetime,
        soc: float | None,
        battery_kw: float | None,
        solar_surplus_kw: float | None,
        prices: Sequence[PricedInterval],
    ) -> CostEstimate:
        """Price observed increases using a representative live charging mix."""
        self.value = self.priced_fraction = None
        start = self._at
        self._at = now if soc is not None else None
        if soc is None:
            return CostEstimate()

        previous = self._inventory
        charge_cost = None
        if (
            previous is not None
            and soc > previous.soc
            and start is not None
            and timedelta(0) < now - start <= _MAX_GAP
            and battery_kw is not None
            and battery_kw > 0
            and solar_surplus_kw is not None
        ):
            # The measured battery power is DC; attribute the AC input to PV first.
            grid_fraction = max(
                0.0, 1 - solar_surplus_kw * self._charge_efficiency / battery_kw
            )
            if grid_fraction == 0:
                charge_cost = 0.0
            elif (rate := _buy_rate(start, now, prices)) is not None:
                charge_cost = rate * grid_fraction / self._charge_efficiency

        inventory = (
            Inventory(soc) if previous is None else previous.at_soc(soc, charge_cost)
        )
        if inventory != previous:
            self._inventory = inventory
            self._store.schedule()
        if inventory.soc:
            self.priced_fraction = inventory.priced_soc / inventory.soc
        if inventory.priced_soc:
            self.value = (inventory.average + self._wear) / self._discharge_efficiency
        return CostEstimate(self.value, self.priced_fraction)
