"""Test Grid Optimizer's config flows with Home Assistant's flow manager."""

import json
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import probatio
import pytest
import pytest_asyncio
from aiohttp import ClientError
from homeassistant import data_entry_flow, loader
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntries,
    ConfigEntry,
    ConfigEntryDisabler,
    ConfigFlowResult,
)
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from custom_components.grid_optimizer.const import DOMAIN
from tests.common import config_entry

pytestmark = pytest.mark.asyncio

_INTEGRATION_DIR = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
_OPTIONAL_SECTIONS_TRANSLATIONS = json.loads(
    (_INTEGRATION_DIR / "translations" / "en.json").read_text(encoding="utf-8")
)["config"]["step"]["optional_sources"]["sections"]
_OPTIONAL_SECTIONS_ICONS = json.loads(
    (_INTEGRATION_DIR / "icons.json").read_text(encoding="utf-8")
)["config"]["step"]["optional_sources"]["sections"]

_REQUIRED_SOURCES = {
    "area": "FI",
    "soc": "sensor.battery",
    "load": "sensor.house_load",
}
_OPTIONAL_INPUT = {
    "battery": {"battery_power": "sensor.late_battery_power"},
    "heating_and_weather": {
        "weather": "weather.late",
        "workday_calendar": "calendar.late",
    },
}
_OPTIONAL_SOURCES = {
    key: source
    for section in _OPTIONAL_INPUT.values()
    for key, source in section.items()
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
    "backup_solar": True,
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
    entry = config_entry(data, options, domain=domain, disabled_by=disabled_by)
    await hass.config_entries.async_add(entry)
    return entry


@pytest_asyncio.fixture
async def nordpool(hass: HomeAssistant) -> ConfigEntry:
    """Add a Nord Pool source with two areas and a non-EUR currency."""
    return await _add_entry(
        hass, "nordpool", {"areas": ["SE3", "FI"], "currency": "SEK"}
    )


@pytest.fixture
def reload_entry(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> Mock:
    reload_entry = Mock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload_entry)
    return reload_entry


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


def _assert_form(
    result: ConfigFlowResult, step: str, errors: dict[str, str] | None = None
) -> str:
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    assert result["errors"] == (errors or {})
    return result["flow_id"]


def _suggested(result: ConfigFlowResult, field: str) -> object:
    schema = result["data_schema"]
    assert schema is not None
    for key, val in schema.schema.items():
        if key == field:
            return key.description["suggested_value"]
        if isinstance(val, data_entry_flow.section):
            for inner in val.schema.schema:
                if inner == field:
                    return inner.description["suggested_value"]
    raise KeyError(field)


def _collapsed(result: ConfigFlowResult) -> dict[str, bool]:
    schema = result["data_schema"]
    assert schema is not None
    return {
        str(key): val.options["collapsed"]
        for key, val in schema.schema.items()
        if isinstance(val, data_entry_flow.section)
    }


async def test_flows_need_an_enabled_nord_pool_entry(hass: HomeAssistant) -> None:
    """Abort setup and reconfiguration while Nord Pool is missing or disabled."""
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "nordpool_missing"

    await _add_entry(
        hass, "nordpool", {"areas": ["FI"]}, disabled_by=ConfigEntryDisabler.USER
    )
    entry = await _add_entry(hass, DOMAIN, _REQUIRED_SOURCES, options=_OPTIONS)
    result = await manager.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "nordpool_missing"


async def test_user_flow_validation_and_duplicate(
    hass: HomeAssistant, nordpool: ConfigEntry
) -> None:
    """Recover from metadata and numeric errors and prevent a second instance."""
    manager = hass.config_entries.flow
    initial = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    flow_id = _assert_form(initial, "user")
    prices = AsyncMock(return_value={"FI": _ROWS})
    _register_prices(hass, prices)

    # Only the areas configured in Nord Pool can be selected.
    assert initial["data_schema"].schema["area"].config["options"] == ["FI", "SE3"]
    with pytest.raises(probatio.Invalid):
        await manager.async_configure(flow_id, {**_REQUIRED_SOURCES, "area": "NO1"})
    prices.assert_not_awaited()

    result = await manager.async_configure(flow_id, _REQUIRED_SOURCES)
    _assert_form(result, "optional_sources")
    assert _collapsed(result) == {
        "battery": True,
        "grid": True,
        "solar": True,
        "heating_and_weather": True,
    }
    prices.assert_awaited_once_with(
        {
            "config_entry": nordpool.entry_id,
            "date": "2026-12-07",
            "areas": ["FI"],
            "currency": "EUR",
        }
    )

    meters = {
        "grid_import_energy": "sensor.import",
        "grid_export_energy": "sensor.export",
    }
    for key, meter in meters.items():
        result = await manager.async_configure(
            flow_id, {**_OPTIONAL_INPUT, "grid": {key: meter}}
        )
        _assert_form(result, "optional_sources", {"base": "grid_meter_pair"})
        assert _suggested(result, key) == meter
        assert _collapsed(result) == {
            "battery": False,
            "grid": False,
            "solar": True,
            "heating_and_weather": False,
        }
    duplicate = dict.fromkeys(meters, "sensor.import")
    result = await manager.async_configure(
        flow_id, {**_OPTIONAL_INPUT, "grid": duplicate}
    )
    _assert_form(result, "optional_sources", {"base": "same_grid_meter"})
    assert _suggested(result, "weather") == _OPTIONAL_SOURCES["weather"]
    optional_input = {
        **_OPTIONAL_INPUT,
        "battery": {
            **_OPTIONAL_INPUT["battery"],
            "invert_battery_power": True,
        },
        "grid": meters,
    }
    optional_sources = {
        **_OPTIONAL_SOURCES,
        **meters,
        "invert_battery_power": True,
    }
    _assert_form(await manager.async_configure(flow_id, optional_input), "battery")

    for zero_field in ("charge_kw", "absorption_kw"):
        with pytest.raises(probatio.Invalid):
            await manager.async_configure(flow_id, {**_LIMITS, zero_field: 0})
    result = await manager.async_configure(
        flow_id, {**_LIMITS, "inverter_kw": 2, "absorption_kw": 5}
    )
    _assert_form(
        result,
        "battery",
        {
            "charge_kw": "charge_above_inverter",
            "absorption_kw": "absorption_above_charge",
        },
    )
    _assert_form(await manager.async_configure(flow_id, _LIMITS), "settings")

    result = await manager.async_configure(
        flow_id, {**_OPTIONS, "terminal_soc": 5, "full_charge_interval_days": 1.5}
    )
    _assert_form(
        result,
        "settings",
        {
            "terminal_soc": "terminal_below_minimum",
            "full_charge_interval_days": "full_charge_interval_not_whole",
        },
    )
    result = await manager.async_configure(
        flow_id, {**_OPTIONS, "full_charge_interval_days": 1.0}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id is None  # Singleton, enforced by the integration manifest.
    assert entry.title == "Grid Optimizer"
    assert entry.data == {
        **_REQUIRED_SOURCES,
        **optional_sources,
        **_LIMITS,
        **_LIMIT_DEFAULTS,
    }
    assert entry.options == {**_OPTIONS, "full_charge_interval_days": 1}
    assert isinstance(entry.options["full_charge_interval_days"], int)
    assert prices.await_count == 1

    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


@pytest.mark.usefixtures("nordpool")
async def test_optional_source_sections_match_translations_and_icons(
    hass: HomeAssistant,
) -> None:
    """Keep every section and field of the form translated and every section iconed."""
    _register_prices(hass, AsyncMock(return_value={"FI": _ROWS}))
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await manager.async_configure(result["flow_id"], _REQUIRED_SOURCES)
    _assert_form(result, "optional_sources")
    sections = probatio.to_field_list(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )
    assert [section["name"] for section in sections] == list(
        _OPTIONAL_SECTIONS_TRANSLATIONS
    )
    assert list(_OPTIONAL_SECTIONS_ICONS) == list(_OPTIONAL_SECTIONS_TRANSLATIONS)
    assert all(icon.startswith("mdi:") for icon in _OPTIONAL_SECTIONS_ICONS.values())
    for section in sections:
        names = {field["name"] for field in section["schema"]}
        strings = _OPTIONAL_SECTIONS_TRANSLATIONS[section["name"]]
        assert set(strings["data"]) == names
        assert set(strings["data_description"]) == names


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
@pytest.mark.usefixtures("nordpool")
async def test_nordpool_error_recovery(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception | ServiceResponse,
    zone_available: bool,
) -> None:
    """Reject unusable market sources and let the same flow succeed on retry."""
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    flow_id = _assert_form(result, "user")
    if isinstance(failure, Exception):
        _register_prices(hass, AsyncMock(side_effect=failure))
    elif failure is not None:
        _register_prices(hass, AsyncMock(return_value=failure))

    with monkeypatch.context() as check:
        if not zone_available:
            check.setattr(dt_util, "async_get_time_zone", AsyncMock(return_value=None))
        result = await manager.async_configure(flow_id, _REQUIRED_SOURCES)
    _assert_form(result, "user", {"base": "cannot_connect"})
    assert not hass.config_entries.async_entries(DOMAIN)

    _register_prices(hass, AsyncMock(return_value={"FI": _ROWS}))
    result = await manager.async_configure(flow_id, _REQUIRED_SOURCES)
    _assert_form(result, "optional_sources")
    _assert_form(await manager.async_configure(flow_id, {}), "battery")


@pytest.mark.usefixtures("nordpool")
@pytest.mark.parametrize("area", ["FI", "SE3"])
async def test_reconfigure_price_area(
    hass: HomeAssistant, reload_entry: Mock, area: str
) -> None:
    """Check a changed price area, but allow hardware edits during an outage."""
    entry = await _add_entry(
        hass,
        DOMAIN,
        {
            **_REQUIRED_SOURCES,
            **_OPTIONAL_SOURCES,
            **_LIMITS,
            **_LIMIT_DEFAULTS,
            "invert_load": True,
            "invert_battery_power": True,
        },
        options=_OPTIONS,
    )
    manager = hass.config_entries.flow
    result = await manager.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    flow_id = _assert_form(result, "reconfigure")
    assert _suggested(result, "area") == "FI"
    assert _suggested(result, "invert_load") is True
    updated_sources = {**_REQUIRED_SOURCES, "area": area, "invert_load": False}
    if area != "FI":
        result = await manager.async_configure(flow_id, updated_sources)
        _assert_form(result, "reconfigure", {"base": "cannot_connect"})
        assert entry.data["area"] == "FI"
        reload_entry.assert_not_called()
        _register_prices(hass, AsyncMock(return_value={area: _ROWS}))

    result = await manager.async_configure(flow_id, updated_sources)
    _assert_form(result, "optional_sources")
    assert _collapsed(result) == {
        "battery": False,
        "grid": True,
        "solar": True,
        "heating_and_weather": False,
    }
    assert _suggested(result, "weather") == _OPTIONAL_SOURCES["weather"]
    assert _suggested(result, "invert_battery_power") is True
    updated_optional = {"workday_calendar": _OPTIONAL_SOURCES["workday_calendar"]}
    updated_optional_input = {"heating_and_weather": updated_optional}
    # Hidden invert_battery_power is stripped automatically when battery_power is cleared.
    result = await manager.async_configure(
        flow_id,
        {
            **updated_optional_input,
            "battery": {"invert_battery_power": True},
        },
    )
    _assert_form(result, "battery")
    assert _suggested(result, "capacity") == _LIMITS["capacity"]
    result = await manager.async_configure(flow_id, {**_LIMITS, "capacity": 12})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {
        **updated_sources,
        **updated_optional,
        **_LIMITS,
        **_LIMIT_DEFAULTS,
        "capacity": 12,
    }
    assert entry.options == _OPTIONS
    reload_entry.assert_called_once_with(entry.entry_id)

    # Completing reconfigure without changing any values skips reloading the entry.
    reload_entry.reset_mock()
    noop = await manager.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    await manager.async_configure(noop["flow_id"], updated_sources)
    await manager.async_configure(noop["flow_id"], updated_optional_input)
    noop_done = await manager.async_configure(
        noop["flow_id"], {**_LIMITS, "capacity": 12}
    )
    assert noop_done["type"] is FlowResultType.ABORT
    assert noop_done["reason"] == "reconfigure_successful"
    reload_entry.assert_not_called()


async def test_options_error_recovery(hass: HomeAssistant, reload_entry: Mock) -> None:
    """Keep invalid options out of the entry and reload after a successful edit."""
    entry = await _add_entry(hass, DOMAIN, _REQUIRED_SOURCES, options=_OPTIONS)
    manager = hass.config_entries.options
    result = await manager.async_init(entry.entry_id)
    flow_id = _assert_form(result, "init")
    assert _suggested(result, "terminal_soc") == _OPTIONS["terminal_soc"]
    result = await manager.async_configure(
        flow_id, {**_OPTIONS, "full_charge_interval_days": 0.5}
    )
    _assert_form(
        result, "init", {"full_charge_interval_days": "full_charge_interval_not_whole"}
    )
    assert _suggested(result, "full_charge_interval_days") == 0.5
    assert entry.options == _OPTIONS
    reload_entry.assert_not_called()

    updated = {
        **_OPTIONS,
        "full_charge_interval_days": 1,
        "minimum_soc": 12,
        "backup_minimum_soc": 5,
        "backup_solar": False,
    }
    result = await manager.async_configure(flow_id, updated)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == updated
    assert entry.data == _REQUIRED_SOURCES
    reload_entry.assert_called_once_with(entry.entry_id)
