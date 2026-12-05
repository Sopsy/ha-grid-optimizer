"""Provide diagnostics without exporting configuration or private data."""

from collections.abc import Mapping
from typing import Literal, TypedDict

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, valid_entity_id

from .coordinator import GridConfigEntry
from .repairs import NordPoolSourceStatus, async_nordpool_source_status

_ENTITY_INPUTS = (
    "soc",
    "battery_health",
    "live_charge_limit",
    "live_discharge_limit",
    "battery_voltage",
    "min_cell_voltage",
    "load",
    "heating_energy",
    "heat_power",
    "outdoor_temperature",
    "weather",
    "solar_irradiance",
    "pv_forecast",
    "pv_power",
    "workday_calendar",
)

type InputStatus = Literal[
    "not_configured", "invalid_reference", "missing_state", "unavailable", "available"
]
type UpdateStatus = Literal["not_started", "pending", "failed", "succeeded"]


class GridDiagnostics(TypedDict):
    """Allowlisted and JSON-serializable integration diagnostics."""

    entry_state: str
    update_status: UpdateStatus
    dispatch_available: bool
    nordpool_source: NordPoolSourceStatus
    nordpool_price_service_registered: bool
    input_state_availability: dict[str, InputStatus]


def _input_status(hass: HomeAssistant, entity_id: object) -> InputStatus:
    if entity_id is None:
        return "not_configured"
    if not isinstance(entity_id, str) or not valid_entity_id(entity_id):
        return "invalid_reference"
    state = hass.states.get(entity_id)
    if state is None:
        return "missing_state"
    if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return "unavailable"
    return "available"


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: GridConfigEntry
) -> GridDiagnostics:
    """Report only statuses, never raw values from inputs or the coordinator."""
    settings: Mapping[str, object] = {**entry.data, **entry.options}
    update_status: UpdateStatus = "not_started"
    dispatch_available = False
    if hasattr(entry, "runtime_data"):
        coordinator = entry.runtime_data
        data = coordinator.data_or_none
        if not coordinator.last_update_success:
            update_status = "failed"
        elif data is None:
            update_status = "pending"
        else:
            update_status = "succeeded"
            dispatch_available = data.plan is not None

    return {
        "entry_state": entry.state.value,
        "update_status": update_status,
        "dispatch_available": dispatch_available,
        "nordpool_source": async_nordpool_source_status(hass, settings),
        "nordpool_price_service_registered": hass.services.has_service(
            "nordpool", "get_prices_for_date"
        ),
        "input_state_availability": {
            key: _input_status(hass, settings.get(key)) for key in _ENTITY_INPUTS
        },
    }
