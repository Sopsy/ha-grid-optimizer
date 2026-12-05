"""Expose the current cost of grid export as an automation signal."""

from typing import override

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import GridConfigEntry
from .entity import GridCoordinatorEntity
from .market import MarketSnapshot

PARALLEL_UPDATES = 0

_DESCRIPTION = BinarySensorEntityDescription(key="export_loses_money")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GridConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the export price signal to the Grid Optimizer service."""
    async_add_entities([ExportLossSensor(entry)])


class ExportLossSensor(GridCoordinatorEntity[MarketSnapshot], BinarySensorEntity):
    """Report whether the supplier would charge for exporting power now."""

    def __init__(self, entry: GridConfigEntry) -> None:
        """Use the same service and registry naming as the other outputs."""
        super().__init__(entry, entry.runtime_data.market_data, _DESCRIPTION)

    @property
    @override
    def is_on(self) -> bool | None:
        snapshot = self.coordinator.data_or_none
        assert snapshot is not None
        return snapshot.current_price.sell < 0 if snapshot.current_price else None
