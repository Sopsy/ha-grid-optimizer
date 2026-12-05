"""Shared registry identity for Grid Optimizer entities."""

from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import DOMAIN
from .coordinator import GridConfigEntry


class GridEntity(SensorEntity):
    """Group all sensors under the optimizer service."""

    _attr_has_entity_name = True

    def _set_identity(self, entry: GridConfigEntry, key: str) -> None:
        self.entity_id = f"sensor.{key}"
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
        )
