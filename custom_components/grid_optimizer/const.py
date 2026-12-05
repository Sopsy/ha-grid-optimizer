"""Constants for Grid Optimizer."""

from typing import Any

from homeassistant.config_entries import ConfigEntry

DOMAIN = "grid_optimizer"
DEFAULT_LOW_CELL_VOLTAGE = 2.95
GRID_METERS = ("grid_import_energy", "grid_export_energy")
ENTITY_INPUTS = (
    "soc",
    "load",
    "battery_health",
    "battery_voltage",
    "min_cell_voltage",
    "max_cell_voltage",
    "battery_power",
    *GRID_METERS,
    "heating_energy",
    "heat_power",
    "outdoor_temperature",
    "weather",
    "solar_irradiance",
    "pv_forecast",
    "pv_power",
    "workday_calendar",
)


def entry_settings(entry: ConfigEntry[Any]) -> dict[str, Any]:
    """Merge configured sources/hardware with user-tunable options."""
    return {**entry.data, **entry.options}
