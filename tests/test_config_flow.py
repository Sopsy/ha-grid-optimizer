"""Test Grid Optimizer's config flows with Home Assistant's flow manager."""

from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from math import nan
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiohttp import ClientError
from homeassistant import loader
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntries,
    ConfigEntry,
    ConfigEntryDisabler,
)
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.grid_optimizer.const import DOMAIN

pytestmark = pytest.mark.asyncio

_SOURCES = {
    "area": "FI",
    "soc": "sensor.battery",
    "load": "sensor.house_load",
    "weather": "weather.late",
    "live_charge_limit": "sensor.late_charge_limit",
    "workday_calendar": "calendar.late",
}
_LIMITS = {
    "capacity": 10,
    "inverter_kw": 5,
    "charge_kw": 4,
    "absorption_kw": 3,
    "import_kw": 6,
    "export_kw": 4,
}
_LIMIT_DEFAULTS = {
    "low_cell_voltage": 2.95,
    "charge_efficiency": 96,
    "discharge_efficiency": 95,
    "wear": 0.01,
}
_OPTIONS = {
    "minimum_soc": 10,
    "terminal_soc": 20,
    "full_charge_interval_days": 0,
    "buy_fee": 0,
    "tax": 0,
    "day_transfer": 0,
    "night_transfer": 0,
    "vat_percent": 0,
    "sell_fee": 0,
}
_ROWS = [
    {
        "start": "2026-12-07T00:00:00+01:00",
        "end": "2026-12-07T00:15:00+01:00",
        "price": 40,
    }
]


@pytest_asyncio.fixture
async def hass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[HomeAssistant]:
    """Set up the HA flow infrastructure without starting integration platforms."""
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    hass.config_entries = ConfigEntries(hass, {})
    monkeypatch.setattr(
        hass.config_entries, "async_setup", AsyncMock(return_value=True)
    )
    hass.config.components.update({"nordpool", "calendar"})
    monkeypatch.setattr(
        dt_util, "utcnow", lambda: datetime(2026, 12, 6, 23, 5, tzinfo=UTC)
    )
    try:
        yield hass
    finally:
        await hass.async_stop(force=True)


async def _add_entry(
    hass: HomeAssistant,
    domain: str,
    data: Mapping[str, object],
    *,
    options: Mapping[str, object] | None = None,
    disabled_by: ConfigEntryDisabler | None = None,
) -> ConfigEntry:
    entry = ConfigEntry(
        domain=domain,
        title=domain,
        source=SOURCE_USER,
        data=data,
        options=options or {},
        unique_id=None,
        version=1,
        minor_version=1,
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
        disabled_by=disabled_by,
    )
    await hass.config_entries.async_add(entry)
    return entry


@pytest_asyncio.fixture
async def nordpool(hass: HomeAssistant) -> ConfigEntry:
    """Add a Nord Pool source with two areas and a non-EUR currency."""
    return await _add_entry(
        hass, "nordpool", {"areas": ["FI", "SE3"], "currency": "SEK"}
    )


def _register_prices(hass: HomeAssistant, prices: AsyncMock) -> None:
    async def get_prices(call: ServiceCall) -> ServiceResponse:
        result: ServiceResponse = await prices(dict(call.data))
        return result

    hass.services.async_register(
        "nordpool",
        "get_prices_for_date",
        get_prices,
        supports_response=SupportsResponse.ONLY,
    )


async def _finish_setup(hass: HomeAssistant, flow_id: str) -> ConfigEntry:
    result = await hass.config_entries.flow.async_configure(flow_id, _OPTIONS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id is None  # Singleton, enforced by the integration manifest.
    assert entry.title == "Grid Optimizer"
    assert entry.options == _OPTIONS
    return entry


async def test_user_flow_validation_and_duplicate(
    hass: HomeAssistant, nordpool: ConfigEntry
) -> None:
    """Recover from metadata and numeric errors and prevent a second instance."""
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    flow_id = result["flow_id"]
    disabled = await _add_entry(
        hass, "nordpool", nordpool.data, disabled_by=ConfigEntryDisabler.USER
    )
    wrong_domain = await _add_entry(hass, "calendar", nordpool.data)
    hass.states.async_set(_SOURCES["live_charge_limit"], "unavailable")
    prices = AsyncMock(return_value={"FI": _ROWS})
    _register_prices(hass, prices)

    for invalid_id in ("missing", wrong_domain.entry_id, disabled.entry_id):
        result = await manager.async_configure(
            flow_id, {**_SOURCES, "nordpool_entry": invalid_id}
        )
        assert result["step_id"] == "user"
        assert result["errors"] == {"nordpool_entry": "invalid_nordpool"}

    inputs = {**_SOURCES, "nordpool_entry": nordpool.entry_id}
    result = await manager.async_configure(flow_id, {**inputs, "area": "NO1"})
    assert result["errors"] == {"area": "invalid_area"}
    prices.assert_not_awaited()

    result = await manager.async_configure(flow_id, {**inputs, "area": " fi "})
    assert result["step_id"] == "battery"
    prices.assert_awaited_once_with(
        {
            "config_entry": nordpool.entry_id,
            "date": "2026-12-07",
            "areas": ["FI"],
        }
    )

    result = await manager.async_configure(
        flow_id, {**_LIMITS, "inverter_kw": 2, "absorption_kw": 5}
    )
    assert result["step_id"] == "battery"
    assert result["errors"] == {
        "charge_kw": "charge_above_inverter",
        "absorption_kw": "absorption_above_charge",
    }
    result = await manager.async_configure(flow_id, {**_LIMITS, "capacity": nan})
    assert result["errors"] == {"capacity": "not_finite"}
    result = await manager.async_configure(flow_id, _LIMITS)
    assert result["step_id"] == "settings"

    result = await manager.async_configure(
        flow_id, {**_OPTIONS, "terminal_soc": 5, "full_charge_interval_days": 1.5}
    )
    assert result["step_id"] == "settings"
    assert result["errors"] == {
        "terminal_soc": "terminal_below_minimum",
        "full_charge_interval_days": "full_charge_interval_not_whole",
    }
    result = await manager.async_configure(flow_id, {**_OPTIONS, "tax": nan})
    assert result["errors"] == {"tax": "not_finite"}
    entry = await _finish_setup(hass, flow_id)
    assert entry.data == {**inputs, **_LIMITS, **_LIMIT_DEFAULTS}
    assert hass.states.get(_SOURCES["weather"]) is None
    assert prices.await_count == 1

    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


@pytest.mark.parametrize(
    ("failure", "zone_available"),
    [
        pytest.param(None, True, id="missing-service"),
        pytest.param(HomeAssistantError("unavailable"), True, id="service-error"),
        pytest.param(ClientError("offline"), True, id="network-error"),
        pytest.param(TimeoutError(), True, id="timeout"),
        pytest.param(KeyError("FI"), True, id="incomplete-service-data"),
        pytest.param({"FI": []}, True, id="empty-area"),
        pytest.param({"SE3": _ROWS}, True, id="missing-area"),
        pytest.param(None, False, id="missing-time-zone"),
    ],
)
async def test_nordpool_error_recovery(
    hass: HomeAssistant,
    nordpool: ConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception | ServiceResponse,
    zone_available: bool,
) -> None:
    """Reject unusable market sources and let the same flow succeed on retry."""
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    flow_id = result["flow_id"]
    if isinstance(failure, Exception):
        _register_prices(hass, AsyncMock(side_effect=failure))
    elif failure is not None:
        _register_prices(hass, AsyncMock(return_value=failure))

    inputs = {**_SOURCES, "nordpool_entry": nordpool.entry_id}
    with monkeypatch.context() as check:
        if not zone_available:
            check.setattr(dt_util, "async_get_time_zone", AsyncMock(return_value=None))
        result = await manager.async_configure(flow_id, inputs)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"nordpool_entry": "cannot_connect"}
    assert not hass.config_entries.async_entries(DOMAIN)

    _register_prices(hass, AsyncMock(return_value={"FI": _ROWS}))
    result = await manager.async_configure(flow_id, inputs)
    assert result["step_id"] == "battery"
    result = await manager.async_configure(flow_id, _LIMITS)
    assert result["step_id"] == "settings"
    entry = await _finish_setup(hass, flow_id)
    assert entry.data == {**inputs, **_LIMITS, **_LIMIT_DEFAULTS}


@pytest.mark.parametrize("area", ["FI", "SE3"])
async def test_reconfigure_market_source(
    hass: HomeAssistant,
    nordpool: ConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
    area: str,
) -> None:
    """Check changed market sources, but allow hardware edits during an outage."""
    reload_entry = Mock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload_entry)
    original_sources = {**_SOURCES, "nordpool_entry": nordpool.entry_id}
    entry = await _add_entry(
        hass,
        DOMAIN,
        {**original_sources, **_LIMITS, **_LIMIT_DEFAULTS},
        options=_OPTIONS,
    )
    manager = hass.config_entries.flow
    result = await manager.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["step_id"] == "reconfigure"
    form = result["data_schema"]
    assert form is not None
    assert next(key for key in form.schema if key == "area").description == {
        "suggested_value": "FI"
    }
    flow_id = result["flow_id"]
    sources = {**original_sources, "area": area}
    del sources["weather"]
    if area != "FI":
        result = await manager.async_configure(flow_id, sources)
        assert result["errors"] == {"nordpool_entry": "cannot_connect"}
        assert entry.data["area"] == "FI"
        reload_entry.assert_not_called()
        _register_prices(hass, AsyncMock(return_value={area: _ROWS}))

    result = await manager.async_configure(flow_id, sources)
    assert result["step_id"] == "battery"
    result = await manager.async_configure(flow_id, {**_LIMITS, "capacity": 12})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {**sources, **_LIMITS, **_LIMIT_DEFAULTS, "capacity": 12}
    assert entry.options == _OPTIONS
    reload_entry.assert_called_once_with(entry.entry_id)


async def test_options_error_recovery(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep invalid options out of the entry and reload after a successful edit."""
    reload_entry = Mock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload_entry)
    entry = await _add_entry(hass, DOMAIN, _SOURCES, options=_OPTIONS)
    manager = hass.config_entries.options
    result = await manager.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    flow_id = result["flow_id"]
    result = await manager.async_configure(
        flow_id, {**_OPTIONS, "full_charge_interval_days": 0.5}
    )
    assert result["errors"] == {
        "full_charge_interval_days": "full_charge_interval_not_whole"
    }
    assert entry.options == _OPTIONS
    reload_entry.assert_not_called()

    updated = {**_OPTIONS, "full_charge_interval_days": 1, "minimum_soc": 12}
    result = await manager.async_configure(flow_id, updated)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == updated
    assert entry.data == _SOURCES
    reload_entry.assert_called_once_with(entry.entry_id)
