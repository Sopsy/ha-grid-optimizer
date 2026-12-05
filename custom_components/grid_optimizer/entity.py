"""Shared entity identity and service device info for Grid Optimizer."""

from typing import Any, override

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from .const import DOMAIN
from .coordinator import GridConfigEntry


class GridEntity(Entity):
    """Group entities under the Grid Optimizer service using HA entity naming."""

    _attr_has_entity_name = True

    def _set_identity(
        self, entry: GridConfigEntry, description: EntityDescription
    ) -> None:
        self.entity_description = description
        self._attr_translation_key = description.key
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
        )


class GridCoordinatorEntity[DataT](
    CoordinatorEntity[DataUpdateCoordinator[Any]], GridEntity
):
    """Share coordinator binding, service identity, and availability."""

    def __init__(
        self,
        entry: GridConfigEntry,
        coordinator: DataUpdateCoordinator[DataT] | DataUpdateCoordinator[DataT | None],
        description: EntityDescription,
    ) -> None:
        """Bind the coordinator and assign service registry identity."""
        super().__init__(coordinator)
        self._set_identity(entry, description)

    @property
    @override
    def available(self) -> bool:
        return super().available and self.coordinator.data_or_none is not None
