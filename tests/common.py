"""Shared helpers for the Grid Optimizer tests."""

from collections.abc import Mapping
from types import MappingProxyType
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntry, ConfigEntryDisabler
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import HomeAssistant

from custom_components.grid_optimizer.const import DOMAIN

ENTRY_ID = "optimizer"


def config_entry(
    data: Mapping[str, object],
    options: Mapping[str, object] | None = None,
    *,
    domain: str = DOMAIN,
    entry_id: str | None = None,
    title: str = "Grid Optimizer",
    unique_id: str | None = None,
    disabled_by: ConfigEntryDisabler | None = None,
) -> ConfigEntry:
    """Build a config entry without adding it to Home Assistant."""
    return ConfigEntry(
        entry_id=entry_id,
        domain=domain,
        title=title,
        source="user",
        data=data,
        options=options,
        unique_id=unique_id,
        disabled_by=disabled_by,
        version=1,
        minor_version=1,
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )


async def async_add_entry[T](
    hass: HomeAssistant, entry: ConfigEntry[T]
) -> ConfigEntry[T]:
    """Register a config entry without setting up its integration."""
    with patch.object(hass.config_entries, "async_setup", new_callable=AsyncMock):
        await hass.config_entries.async_add(entry)
    return entry


async def async_write_stores(hass: HomeAssistant) -> None:
    """Write delayed saves to disk, as Home Assistant does when it shuts down."""
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
