"""Home Assistant integration for Grid Optimizer."""

from datetime import datetime

from homeassistant.const import Platform
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_utc_time_change,
)
from homeassistant.util import dt as dt_util

from .const import DISPATCH_INPUTS
from .coordinator import GridConfigEntry, GridCoordinator, load_store
from .full_charge import full_charge_store
from .market import price_store

PLATFORMS = (Platform.SENSOR,)


async def async_setup_entry(hass: HomeAssistant, entry: GridConfigEntry) -> None:
    """Set up the planner and expose its sensors."""
    coordinator = entry.runtime_data = GridCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def refresh(_now: datetime) -> None:
        await coordinator.async_refresh()

    @callback
    def load_changed(_event: Event[EventStateChangedData]) -> None:
        if coordinator.async_observe_load(dt_util.utcnow()):
            coordinator.async_check_dispatch()

    @callback
    def battery_changed(_event: Event[EventStateChangedData]) -> None:
        coordinator.async_check_dispatch()

    load_entities = [coordinator.load_entity_id]
    if heat := coordinator.heat_entity_id:
        load_entities.append(heat)
    entry.async_on_unload(
        async_track_state_change_event(hass, load_entities, load_changed)
    )
    entry.async_on_unload(
        async_dispatcher_connect(
            hass, coordinator.full_charge.signal, coordinator.async_check_dispatch
        )
    )
    entry.async_on_unload(
        async_track_state_change_event(
            hass,
            {entry.data[key] for key in DISPATCH_INPUTS if key in entry.data},
            battery_changed,
        )
    )
    entry.async_on_unload(
        async_track_utc_time_change(
            hass,
            refresh,
            minute=range(0, 60, 5),
            second=0,
        )
    )


async def async_unload_entry(hass: HomeAssistant, entry: GridConfigEntry) -> None:
    """Unload planner sensors and listeners."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: GridConfigEntry) -> None:
    """Remove saved integration data when the entry is deleted."""
    await load_store(hass, entry.entry_id).async_remove()
    await price_store(hass, entry.entry_id).async_remove()
    await full_charge_store(hass, entry.entry_id).async_remove()
