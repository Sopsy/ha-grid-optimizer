"""Home Assistant integration for Grid Optimizer."""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import GridConfigEntry, GridCoordinator
from .storage import STORE_NAMES, entry_store

PLATFORMS = (Platform.SENSOR, Platform.BINARY_SENSOR)


async def async_setup_entry(hass: HomeAssistant, entry: GridConfigEntry) -> None:
    """Set up the planner and expose its sensors."""
    coordinator = entry.runtime_data = GridCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_start_listeners()


async def async_unload_entry(hass: HomeAssistant, entry: GridConfigEntry) -> None:
    """Unload planner sensors and listeners."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: GridConfigEntry) -> None:
    """Remove saved integration data when the entry is deleted."""
    for name in STORE_NAMES:
        await entry_store(hass, entry.entry_id, name).async_remove()
