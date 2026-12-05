"""Smoke-test the custom integration on Home Assistant 2026.12 Core."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copytree, ignore_patterns
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant import bootstrap, loader
from homeassistant.components.config.config_entries import (
    ConfigManagerFlowIndexView,
    OptionManagerFlowIndexView,
)
from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.const import (
    PERCENTAGE,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.icon import async_get_icons
from homeassistant.util import dt as dt_util

from custom_components.grid_optimizer.storage import entry_store

AREA = "FI"
FIRST = datetime(2026, 12, 7, 6, tzinfo=UTC)
STRATEGY = "sensor.grid_optimizer_planned_battery_mode"
DISPATCH_PLAN = "sensor.grid_optimizer_battery_dispatch_plan"
PLANNED_IMPORTS = "sensor.grid_optimizer_planned_imports"
PLANNED_EXPORTS = "sensor.grid_optimizer_planned_exports"
PRICES = "sensor.grid_optimizer_price_feed_updated"
IMPORT_PRICE = "sensor.grid_optimizer_import_price"
EXPORT_COMPENSATION = "sensor.grid_optimizer_export_compensation"
EXPORT_LOSS = "binary_sensor.grid_optimizer_export_loses_money"
EFFECTIVE_CAPACITY = "sensor.grid_optimizer_effective_battery_capacity"
BACKUP_RUNTIME = "sensor.grid_optimizer_battery_backup_runtime"
TIME_TO_FULL = "sensor.grid_optimizer_battery_time_to_full"
BATTERY_COST = "sensor.grid_optimizer_battery_output_cost"
MINIMUM_SOC = "sensor.grid_optimizer_battery_discharge_floor"
CELL_VOLTAGE = "sensor.minimum_cell_voltage"
LAST_FULL = "sensor.grid_optimizer_last_full_battery_charge"
BATTERY_HEALTH = "sensor.battery_health"
BATTERY_POWER = "sensor.measured_battery_power"
DAILY_SAVINGS = "sensor.grid_optimizer_daily_savings"
MONTHLY_SAVINGS = "sensor.grid_optimizer_monthly_savings"
GRID_IMPORT_METER = "sensor.site_import_energy"
GRID_EXPORT_METER = "sensor.site_export_energy"
LOAD_SOURCE = "sensor.house_load"
LOAD_FORECAST = "sensor.grid_optimizer_household_load_forecast"
LOAD_DEVIATION = "sensor.grid_optimizer_load_forecast_deviation"
HEAT_SOURCE = "sensor.fireplace_heat"
HEAT_FORECAST = "sensor.grid_optimizer_external_heat_forecast"
WEATHER = "weather.local"
OUTDOOR = "sensor.outdoor_temperature"
PV_POWER = "sensor.pv_power"
IRRADIANCE = "sensor.solar_irradiance"
HEATING_METER = "sensor.heating_electricity"
INVERT_OPTIONAL_POWER = {
    f"invert_{source}": True
    for source in (
        "battery_power",
        "pv_power",
        "heat_power",
    )
}


def current_dispatch(hass):
    return hass.states.get(DISPATCH_PLAN).attributes["plan"][0]


def before_vat(hass):
    return hass.states.get(IMPORT_PRICE).attributes["before_vat"]


@pytest.mark.asyncio
async def test_setup_options_reconfigure_unavailable_and_unload(
    tmp_path, monkeypatch, caplog
):
    copytree(
        Path("custom_components"),
        tmp_path / "custom_components",
        ignore=ignore_patterns("__pycache__"),
    )
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    await hass.config.async_set_time_zone("Europe/Tallinn")
    hass.config_entries = ConfigEntries(hass, {})
    assert await bootstrap.async_load_base_functionality(hass)
    await hass.async_start()
    caplog.set_level("INFO", logger="custom_components.grid_optimizer.coordinator")
    monkeypatch.setattr(dt_util, "utcnow", lambda: FIRST + timedelta(minutes=10))
    scheduled_cancellations = []

    def track_refresh(*_args, **_kwargs):
        cancel = Mock(return_value=None)
        scheduled_cancellations.append(cancel)
        return cancel

    schedule = Mock(side_effect=track_refresh)
    monkeypatch.setattr(
        "custom_components.grid_optimizer.coordinator.async_track_utc_time_change",
        schedule,
    )
    try:
        nordpool = ConfigEntry(
            domain="nordpool",
            title="Nord Pool",
            source="user",
            data={"areas": [AREA]},
            options={},
            unique_id=None,
            version=1,
            minor_version=1,
            discovery_keys={},
            subentries_data=None,
        )
        with patch.object(hass.config_entries, "async_setup", new_callable=AsyncMock):
            await hass.config_entries.async_add(nordpool)
        hass.config.components.update({"nordpool", "calendar"})

        prices_called = []
        calendar_called = []
        weather_called = []
        workday_events = [{"start": "2026-12-07", "end": "2026-12-08"}]
        calendar_failed = False
        prices_failed = False
        full_market = False
        delivery_start = FIRST

        async def prices(call: ServiceCall):
            assert call.data["config_entry"] == nordpool.entry_id
            assert call.data["areas"] == [AREA]
            assert call.data["currency"] == "EUR"
            prices_called.append(call.data["date"])
            if prices_failed:
                raise HomeAssistantError("Nord Pool offline")
            if full_market:
                midnight = datetime.fromisoformat(call.data["date"]).replace(tzinfo=UTC)
                start = midnight - timedelta(hours=1)  # Oslo midnight in December.
                points = enumerate((40, 300) * 12)
            else:
                if call.data["date"] != delivery_start.date().isoformat():
                    return {AREA: []}
                start = delivery_start
                points = enumerate((40, 20, 300, 20), start=-1)
            return {
                AREA: [
                    {
                        "start": (start + timedelta(hours=i)).isoformat(),
                        "end": (start + timedelta(hours=i + 1)).isoformat(),
                        "price": price,
                    }
                    for i, price in points
                ]
            }

        async def calendar(call: ServiceCall):
            calendar_called.append(call)
            if calendar_failed:
                raise RuntimeError("Calendar offline")
            return {"calendar.workdays": {"events": workday_events}}

        async def weather(call: ServiceCall):
            weather_called.append(call)
            assert call.data["type"] == "hourly"
            return {
                WEATHER: {
                    "forecast": [
                        {
                            "datetime": (FIRST + timedelta(hours=1)).isoformat(),
                            "temperature": -10,
                            "condition": "cloudy",
                        }
                    ]
                    if len(weather_called) > 1
                    else []
                }
            }

        def publish_pv(value: int, unit: str = "W") -> None:
            hass.states.async_set(
                PV_POWER,
                str(value),
                {"unit_of_measurement": unit},
                timestamp=dt_util.utcnow().timestamp(),
            )

        def publish_irradiance(value: str) -> None:
            hass.states.async_set(
                IRRADIANCE,
                value,
                {"unit_of_measurement": "W/m²"},
                timestamp=dt_util.utcnow().timestamp(),
            )

        def publish_heating(value: str, unit: str = "Wh") -> None:
            hass.states.async_set(
                HEATING_METER,
                value,
                {"unit_of_measurement": unit},
                timestamp=dt_util.utcnow().timestamp(),
            )

        def publish_grid(imported: str, exported: str) -> None:
            for entity, value in (
                (GRID_IMPORT_METER, imported),
                (GRID_EXPORT_METER, exported),
            ):
                hass.states.async_set(
                    entity,
                    value,
                    {"unit_of_measurement": "kWh"},
                    timestamp=dt_util.utcnow().timestamp(),
                )

        hass.services.async_register(
            "nordpool",
            "get_prices_for_date",
            prices,
            supports_response=SupportsResponse.ONLY,
        )
        hass.services.async_register(
            "calendar", "get_events", calendar, supports_response=SupportsResponse.ONLY
        )
        hass.services.async_register(
            "weather", "get_forecasts", weather, supports_response=SupportsResponse.ONLY
        )
        hass.states.async_set("sensor.battery", "0", {"unit_of_measurement": "%"})
        hass.states.async_set(CELL_VOLTAGE, "3.2", {"unit_of_measurement": "V"})
        hass.states.async_set(BATTERY_POWER, "0", {"unit_of_measurement": "W"})
        hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "W"})
        hass.states.async_set(HEAT_SOURCE, "0", {"unit_of_measurement": "W"})
        hass.states.async_set(OUTDOOR, "-4", {"unit_of_measurement": "°C"})
        hass.states.async_set("sensor.solar_forecast", "0")
        publish_pv(0)
        publish_irradiance("0")
        publish_heating("10000")
        publish_grid("100", "200")
        required_inputs = {
            "area": AREA,
            "soc": "sensor.battery",
            "load": LOAD_SOURCE,
        }
        optional_inputs = {
            "min_cell_voltage": CELL_VOLTAGE,
            "battery_power": BATTERY_POWER,
            "grid_import_energy": GRID_IMPORT_METER,
            "grid_export_energy": GRID_EXPORT_METER,
            "heating_energy": HEATING_METER,
            "heat_power": HEAT_SOURCE,
            "weather": WEATHER,
            "outdoor_temperature": OUTDOOR,
            "solar_irradiance": IRRADIANCE,
            "workday_calendar": "calendar.workdays",
            "pv_forecast": "sensor.solar_forecast",
            "pv_power": PV_POWER,
        }
        limits = {
            "capacity": 10,
            "inverter_kw": 5,
            "charge_kw": 5,
            "absorption_kw": 5,
            "import_kw": 6,
            "export_kw": 4,
        }
        settings = {
            "minimum_soc": 0,
            "terminal_soc": 0,
            "tax": 0.01,
            "day_transfer": 0.04,
            "night_transfer": 0.02,
            "vat_percent": 24,
            "sell_fee": 0.03,
        }

        flow = hass.config_entries.flow
        user = await flow.async_init("grid_optimizer", context={"source": "user"})
        view = ConfigManagerFlowIndexView(flow)
        required_fields = {
            field["name"]: field
            for field in view._prepare_result_json(user)["data_schema"]
        }
        assert required_fields.keys() == {*required_inputs, "invert_load"}
        assert all(required_fields[key]["required"] for key in required_inputs)
        assert not required_fields["invert_load"]["required"]
        assert required_fields["invert_load"]["selector"] == {"boolean": {}}
        assert "visible" in required_fields["invert_load"]
        assert user["last_step"] is False
        flow_id = user["flow_id"]
        optional_form = await flow.async_configure(flow_id, required_inputs)
        assert optional_form["step_id"] == "optional_sources"
        assert optional_form["last_step"] is False
        optional_sections = view._prepare_result_json(optional_form)["data_schema"]
        assert [section["name"] for section in optional_sections] == [
            "battery",
            "grid",
            "solar",
            "heating_and_weather",
        ]
        assert all(
            section["type"] == "expandable" and section["expanded"] is False
            for section in optional_sections
        )
        optional_fields = {
            field["name"]: field
            for section in optional_sections
            for field in section["schema"]
        }
        section_by_field = {
            field["name"]: section["name"]
            for section in optional_sections
            for field in section["schema"]
        }

        def group_optional(flat: dict[str, object]) -> dict[str, dict[str, object]]:
            grouped: dict[str, dict[str, object]] = {}
            for key, value in flat.items():
                grouped.setdefault(section_by_field[key], {})[key] = value
            return grouped

        assert optional_fields.keys() == {
            *optional_inputs,
            "battery_health",
            "battery_voltage",
            "max_cell_voltage",
            *INVERT_OPTIONAL_POWER,
        }
        assert not any(field.get("required") for field in optional_fields.values())
        assert all(
            optional_fields[key]["selector"] == {"boolean": {}}
            and "visible" in optional_fields[key]
            for key in INVERT_OPTIONAL_POWER
        )
        assert optional_fields["battery_health"]["selector"] == {
            "entity": {
                "filter": [{"domain": ["sensor"], "unit_of_measurement": ["%"]}],
                "multiple": False,
                "reorder": False,
            }
        }
        assert optional_fields["weather"]["selector"]["entity"]["filter"] == [
            {"domain": ["weather"]}
        ]
        assert optional_fields["outdoor_temperature"]["selector"]["entity"][
            "filter"
        ] == [{"device_class": ["temperature"], "domain": ["sensor"]}]
        assert required_fields["area"]["selector"]["select"]["options"] == [AREA]
        one_meter = dict(optional_inputs)
        del one_meter["grid_export_energy"]
        incomplete = await flow.async_configure(flow_id, group_optional(one_meter))
        assert incomplete["errors"] == {"base": "grid_meter_pair"}
        duplicate = await flow.async_configure(
            flow_id,
            group_optional(
                {**optional_inputs, "grid_export_energy": GRID_IMPORT_METER}
            ),
        )
        assert duplicate["errors"] == {"base": "same_grid_meter"}
        battery_form = await flow.async_configure(
            flow_id, group_optional(optional_inputs)
        )
        assert battery_form["step_id"] == "battery"
        assert battery_form["last_step"] is False
        assert prices_called == ["2026-12-07"]
        prices_called.clear()
        battery_fields = {
            field["name"]: field
            for field in view._prepare_result_json(battery_form)["data_schema"]
        }
        assert battery_fields.keys().isdisjoint({"minimum_soc", "terminal_soc"})
        assert battery_fields["low_cell_voltage"]["default"] == 2.95
        invalid_limits = await flow.async_configure(
            flow_id, {**limits, "absorption_kw": 6}
        )
        assert invalid_limits["errors"] == {"absorption_kw": "absorption_above_charge"}
        settings_form = await flow.async_configure(flow_id, limits)
        assert settings_form["step_id"] == "settings"
        assert settings_form["last_step"] is True
        fields = {
            field["name"]: field
            for field in view._prepare_result_json(settings_form)["data_schema"]
        }
        assert fields.keys() == {
            *settings,
            "buy_fee",
            "full_charge_interval_days",
            "backup_solar",
            "backup_minimum_soc",
        }
        assert fields["minimum_soc"]["default"] == 10
        assert fields["terminal_soc"]["default"] == 50
        assert fields["full_charge_interval_days"]["default"] == 0
        assert fields["full_charge_interval_days"]["selector"]["number"]["step"] == 1
        assert fields["backup_solar"]["default"] is True
        assert not fields["backup_minimum_soc"].get("required", False)
        invalid_settings = await flow.async_configure(
            flow_id, {**settings, "minimum_soc": 10}
        )
        assert invalid_settings["errors"] == {"terminal_soc": "terminal_below_minimum"}

        hass.states.async_set("calendar.workdays", "on")
        hass.states.async_set(
            WEATHER, "cloudy", {"temperature": 3, "temperature_unit": "°C"}
        )
        hass.states.async_set("sensor.solar_forecast", "0", {"forecast": []})
        result = await flow.async_configure(flow_id, settings)
        entry = result["result"]
        await hass.async_block_till_done()
        assert entry.state == ConfigEntryState.LOADED
        assert entry.title == "Grid Optimizer"
        assert entry.data["area"] == AREA
        assert entry.options == {
            **settings,
            "buy_fee": 0,
            "full_charge_interval_days": 0,
            "backup_solar": True,
        }
        assert entry.options.keys().isdisjoint(entry.data)
        assert len(weather_called) == 1

        devices = dr.async_get(hass)
        entities = er.async_get(hass)
        (service,) = dr.async_entries_for_config_entry(devices, entry.entry_id)
        assert service.entry_type == dr.DeviceEntryType.SERVICE
        assert service.name == entry.title
        assert entities.async_get(MINIMUM_SOC) is not None
        sensors = er.async_entries_for_config_entry(entities, entry.entry_id)
        assert len(sensors) == 19
        assert {sensor.device_id for sensor in sensors} == {service.id}
        for sensor in sensors:
            assert sensor.entity_id.startswith(f"{sensor.domain}.grid_optimizer_")
            assert sensor.unique_id == f"{entry.entry_id}_{sensor.translation_key}"
        assert entities.async_get(EXPORT_LOSS).original_name == "Export loses money"
        assert entities.async_get(PLANNED_IMPORTS).original_name == "Planned imports"
        assert entities.async_get(PLANNED_EXPORTS).original_name == "Planned exports"
        assert entities.async_get(DAILY_SAVINGS).original_name == "Daily savings"
        assert entities.async_get(MONTHLY_SAVINGS).original_name == "Monthly savings"
        assert (
            entities.async_get(LOAD_DEVIATION).original_name
            == "Load forecast deviation"
        )
        diagnostics = {
            sensor.entity_id
            for sensor in sensors
            if sensor.entity_category == EntityCategory.DIAGNOSTIC
        }
        assert {PRICES, LAST_FULL, MINIMUM_SOC, LOAD_DEVIATION} <= diagnostics
        assert entities.async_get(STRATEGY).original_name == "Planned battery mode"
        assert (
            entities.async_get(MINIMUM_SOC).original_name == "Battery discharge floor"
        )
        # A 0% SOC reading at startup is treated as unready rather than 0 h runtime.
        for entity in (
            STRATEGY,
            DISPATCH_PLAN,
            PLANNED_IMPORTS,
            PLANNED_EXPORTS,
            BACKUP_RUNTIME,
            TIME_TO_FULL,
            LAST_FULL,
            BATTERY_COST,
        ):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        assert "Dispatch unavailable" not in caplog.text
        hass.states.async_set("sensor.battery", "10", {"unit_of_measurement": "%"})
        await hass.async_block_till_done()
        assert float(hass.states.get(BACKUP_RUNTIME).state) == pytest.approx(0.95)
        assert float(hass.states.get(TIME_TO_FULL).state) == pytest.approx(
            8.9 / 4.8 + 2
        )
        for entity in (BACKUP_RUNTIME, TIME_TO_FULL):
            assert hass.states.get(entity).attributes["unit_of_measurement"] == "h"
            assert hass.states.get(entity).attributes["device_class"] == "duration"
        assert hass.states.get(LAST_FULL).state == STATE_UNKNOWN
        assert hass.states.get(BATTERY_COST).state == STATE_UNKNOWN

        # With backup_solar enabled, missing solar forecast also marks backup runtime unknown;
        # missing outdoor temperature or weather marks load-dependent outputs unknown.
        hass.states.async_set("sensor.solar_forecast", STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        for entity in (STRATEGY, BACKUP_RUNTIME, TIME_TO_FULL):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        hass.states.async_set("sensor.solar_forecast", "0", {"forecast": []})
        await hass.async_block_till_done()
        assert float(hass.states.get(BACKUP_RUNTIME).state) == pytest.approx(0.95)

        hass.states.async_set(OUTDOOR, STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        for entity in (LOAD_FORECAST, STRATEGY, BACKUP_RUNTIME, TIME_TO_FULL):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        assert float(hass.states.get(HEAT_FORECAST).state) == 0
        hass.states.async_set(OUTDOOR, "-4", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        assert float(hass.states.get(LOAD_FORECAST).state) == 1000

        hass.states.async_set(WEATHER, STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        for entity in (LOAD_FORECAST, STRATEGY, BACKUP_RUNTIME, TIME_TO_FULL):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        hass.states.async_set(
            WEATHER, "cloudy", {"temperature": 3, "temperature_unit": "°C"}
        )
        await hass.async_block_till_done()
        assert float(hass.states.get(LOAD_FORECAST).state) == 1000
        caplog.clear()
        icons = await async_get_icons(hass, "entity", {"grid_optimizer"})
        for domain, mappings in icons["grid_optimizer"].items():
            assert set(mappings) == {
                sensor.translation_key for sensor in sensors if sensor.domain == domain
            }
            assert all(icon["default"].startswith("mdi:") for icon in mappings.values())
        assert icons["grid_optimizer"]["binary_sensor"]["export_loses_money"][
            "state"
        ] == {"on": "mdi:cash-minus"}
        sensor_icons = icons["grid_optimizer"]["sensor"]
        # The MDI tower arrows are named from the grid's perspective.
        assert sensor_icons["planned_battery_mode"]["state"] == {
            "import": "mdi:transmission-tower-export",
            "export": "mdi:transmission-tower-import",
            "forbid": "mdi:home-battery",
            "passthrough": "mdi:solar-power-variant-outline",
        }

        state = hass.states.get(STRATEGY)
        assert state.state == "import"
        assert (
            state.attributes["friendly_name"] == "Grid Optimizer Planned battery mode"
        )
        assert state.attributes["end_soc"] == 50
        assert "plan" not in state.attributes
        assert "start" not in state.attributes
        report = hass.states.get(DISPATCH_PLAN).attributes
        current = report["plan"][0]
        assert not report.keys() & current.keys()
        assert {
            "horizon_end",
            "planned_terminal_soc",
            "valid_until",
            "maintenance_due",
        }.isdisjoint(report)
        assert current["grid_charge_kw"] == pytest.approx(5)
        assert current["buy_eur_per_kwh"] == pytest.approx(0.0868)
        assert float(hass.states.get(IMPORT_PRICE).state) == pytest.approx(
            current["buy_eur_per_kwh"]
        )
        assert entities.async_get(IMPORT_PRICE).original_name == "Import price"
        export_compensation = hass.states.get(EXPORT_COMPENSATION)
        assert float(export_compensation.state) == pytest.approx(-0.01)
        assert hass.states.get(EXPORT_LOSS).state == STATE_ON
        assert float(export_compensation.state) == pytest.approx(
            current["sell_eur_per_kwh"]
        )
        assert entities.async_get(EXPORT_COMPENSATION).original_name == (
            "Export compensation"
        )
        for entity in (
            IMPORT_PRICE,
            EXPORT_COMPENSATION,
            BATTERY_COST,
        ):
            assert (
                hass.states.get(entity).attributes["unit_of_measurement"] == "EUR/kWh"
            )
            assert hass.states.get(entity).attributes["state_class"] == "measurement"
            options = entities.async_get(entity).options["sensor"]
            assert options["suggested_display_precision"] == 3
        for entity in (
            LOAD_FORECAST,
            LOAD_DEVIATION,
            HEAT_FORECAST,
            EFFECTIVE_CAPACITY,
            BACKUP_RUNTIME,
            TIME_TO_FULL,
            MINIMUM_SOC,
        ):
            assert hass.states.get(entity).attributes["state_class"] == "measurement"
        assert (
            entities.async_get(MINIMUM_SOC).options["sensor"][
                "suggested_display_precision"
            ]
            == 1
        )
        assert current["load_kw"] == 1
        assert current["pv_kw"] == 0
        for sensor, period_reset in (
            (DAILY_SAVINGS, "2026-12-07T00:00:00+02:00"),
            (MONTHLY_SAVINGS, "2026-12-01T00:00:00+02:00"),
        ):
            initial_savings = hass.states.get(sensor)
            assert float(initial_savings.state) == 0.0
            assert initial_savings.attributes["covered_hours"] == 0
            assert initial_savings.attributes["last_reset"] == period_reset
        hass.states.async_set(GRID_IMPORT_METER, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        for entity in (DAILY_SAVINGS, MONTHLY_SAVINGS):
            assert hass.states.get(entity).state == STATE_UNKNOWN
            assert "covered_hours" not in hass.states.get(entity).attributes
        publish_grid("100", "200")
        await hass.async_block_till_done()
        assert float(hass.states.get(DAILY_SAVINGS).state) == 0.0
        planned_imports = hass.states.get(PLANNED_IMPORTS)
        assert planned_imports.attributes["device_class"] == "monetary"
        assert planned_imports.attributes["unit_of_measurement"] == "EUR"
        assert "state_class" not in planned_imports.attributes
        assert float(planned_imports.state) == round(
            (5 / 6) * current["grid_charge_kw"] * current["buy_eur_per_kwh"], 2
        )
        assert planned_imports.attributes["slot_count"] == 1
        assert planned_imports.attributes["slots"] == [
            {
                "start": "2026-12-07T08:10:00+02:00",
                "end": "2026-12-07T09:00:00+02:00",
            }
        ]
        planned_exports = hass.states.get(PLANNED_EXPORTS)
        assert planned_exports.attributes["device_class"] == "monetary"
        assert planned_exports.attributes["unit_of_measurement"] == "EUR"
        assert "state_class" not in planned_exports.attributes
        assert float(planned_exports.state) == round(
            report["plan"][1]["battery_export_kw"]
            * report["plan"][1]["sell_eur_per_kwh"],
            2,
        )
        assert planned_exports.attributes["slot_count"] == 1
        assert planned_exports.attributes["slots"] == [
            {
                "start": "2026-12-07T09:00:00+02:00",
                "end": "2026-12-07T10:00:00+02:00",
            }
        ]
        forecast = hass.states.get(LOAD_FORECAST)
        assert float(forecast.state) == 1000
        assert forecast.attributes["forecast"][0] == {
            "datetime": "2026-12-07T08:00:00+02:00",
            "watts": 1000,
        }
        assert (
            entities.async_get(HEAT_FORECAST).original_name == "External heat forecast"
        )
        heat = hass.states.get(HEAT_FORECAST)
        assert float(heat.state) == 0
        assert heat.attributes["unit_of_measurement"] == "W"
        assert len(heat.attributes["forecast"]) == len(forecast.attributes["forecast"])
        assert all(row["watts"] == 0 for row in heat.attributes["forecast"])
        assert current["end"] == (FIRST + timedelta(hours=1)).isoformat()
        assert "valid_until" not in current
        assert report["plan"][1]["strategy"] == "export"
        assert report["plan"][1]["sell_eur_per_kwh"] == pytest.approx(0.27)
        assert hass.states.get(PRICES).attributes["prices"] == [
            {"t": "2026-12-07T07:00:00+02:00", "p": 0.09, "r": 0.04},
            {"t": "2026-12-07T08:00:00+02:00", "p": 0.07, "r": 0.02},
            {"t": "2026-12-07T09:00:00+02:00", "p": 0.35, "r": 0.30},
            {"t": "2026-12-07T10:00:00+02:00", "p": 0.07, "r": 0.02},
        ]
        assert before_vat(hass) == pytest.approx(0.07)
        capacity = hass.states.get(EFFECTIVE_CAPACITY)
        assert float(capacity.state) == 10
        assert capacity.attributes["rated_capacity_kwh"] == 10
        minimum_soc = hass.states.get(MINIMUM_SOC)
        assert float(minimum_soc.state) == 0
        assert minimum_soc.attributes["unit_of_measurement"] == PERCENTAGE
        assert minimum_soc.attributes["configured_minimum_soc"] == 0
        assert minimum_soc.attributes["low_cell_discharge_floor"] == 0
        feed_timestamp = hass.states.get(PRICES).state
        assert datetime.fromisoformat(feed_timestamp) == FIRST + timedelta(minutes=10)
        assert hass.states.get(LOAD_DEVIATION).state == STATE_UNKNOWN
        now = FIRST + timedelta(minutes=15)
        monkeypatch.setattr(dt_util, "utcnow", lambda: now)
        await schedule.call_args.args[1](now)
        assert hass.states.get(STRATEGY).attributes["end_soc"] == 46
        assert hass.states.get(LOAD_DEVIATION).state == STATE_UNKNOWN
        assert current_dispatch(hass)["grid_charge_kw"] == pytest.approx(5)
        assert float(hass.states.get(LOAD_FORECAST).state) == 1000

        now += timedelta(minutes=5)
        await schedule.call_args.args[1](now)
        assert hass.states.get(STRATEGY).state == "import"
        assert prices_called == ["2026-12-07"]
        assert len(calendar_called) == 1

        now += timedelta(minutes=10)
        await schedule.call_args.args[1](now)
        # The first completed quarter has no prior trained history to compare against.
        assert hass.states.get(LOAD_DEVIATION).state == STATE_UNKNOWN

        now = FIRST + timedelta(hours=1)
        # Enough charge to sell through the peak on every replan, not just a remainder.
        hass.states.async_set("sensor.battery", "60", {"unit_of_measurement": "%"})
        await hass.async_block_till_done()
        previous_plan = entry.runtime_data.data
        with patch.object(entry.runtime_data, "async_refresh", new_callable=AsyncMock):
            await schedule.call_args.args[1](now)
        assert hass.states.get(EXPORT_LOSS).state == STATE_OFF
        assert before_vat(hass) == pytest.approx(0.35)
        assert float(hass.states.get(IMPORT_PRICE).state) == pytest.approx(0.434)
        assert float(hass.states.get(EXPORT_COMPENSATION).state) == pytest.approx(0.27)
        assert entry.runtime_data.data is previous_plan
        # A state write at the boundary must not manufacture a dispatch withdrawal.
        entry.runtime_data.async_update_listeners()
        assert hass.states.get(STRATEGY).state == "import"
        await schedule.call_args.args[1](now)
        assert current_dispatch(hass)["start"] == now.isoformat()
        assert before_vat(hass) == pytest.approx(0.35)
        assert float(hass.states.get(IMPORT_PRICE).state) == pytest.approx(0.434)
        assert float(hass.states.get(EXPORT_COMPENSATION).state) == pytest.approx(0.27)
        assert hass.states.get(PRICES).state == feed_timestamp
        assert prices_called == ["2026-12-07", "2026-12-07"]
        assert len(calendar_called) == 2

        recommendation = hass.states.get(STRATEGY)
        live_prices = {
            entity: hass.states.get(entity).last_updated
            for entity in (IMPORT_PRICE, EXPORT_COMPENSATION, EXPORT_LOSS)
        }
        now += timedelta(minutes=5)
        with patch.object(
            entry.runtime_data,
            "_async_plan",
            wraps=entry.runtime_data._async_plan,
        ) as build_plan:
            await schedule.call_args.args[1](now)
        assert build_plan.call_count == 1
        assert current_dispatch(hass)["start"] == now.isoformat()
        assert hass.states.get(STRATEGY).last_updated == recommendation.last_updated
        assert all(
            hass.states.get(entity).last_updated == updated
            for entity, updated in live_prices.items()
        )

        run_in_executor = hass.async_add_executor_job

        async def cross_boundary_during_solve(job, *args):
            nonlocal now
            result = await run_in_executor(job, *args)
            if getattr(job, "__name__", None) == "optimize":
                now = result.steps[0].slot.end
            return result

        with patch.object(hass, "async_add_executor_job", cross_boundary_during_solve):
            await entry.runtime_data.async_refresh()
        assert entry.runtime_data.data.plan is None
        assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
        assert hass.states.get(DISPATCH_PLAN).state == STATE_UNKNOWN
        assert hass.states.get(LOAD_FORECAST).state != STATE_UNKNOWN

        now = FIRST + timedelta(hours=1, minutes=30)
        monkeypatch.setattr(dt_util, "utcnow", lambda: now)
        calendar_failed = True
        caplog.clear()
        for _ in range(2):
            await entry.runtime_data.async_refresh()
            for entity in (
                IMPORT_PRICE,
                PRICES,
                LOAD_FORECAST,
                STRATEGY,
                DISPATCH_PLAN,
                PLANNED_IMPORTS,
                PLANNED_EXPORTS,
                BACKUP_RUNTIME,
                TIME_TO_FULL,
            ):
                assert hass.states.get(entity).state == STATE_UNKNOWN
            assert "before_vat" not in hass.states.get(IMPORT_PRICE).attributes
            assert "prices" not in hass.states.get(PRICES).attributes
            assert float(hass.states.get(EXPORT_COMPENSATION).state) == pytest.approx(
                0.27
            )
            assert hass.states.get(EXPORT_LOSS).state == STATE_OFF
        assert caplog.text.count("Workday calendar calendar.workdays failed:") == 1
        assert len(calendar_called) == 3

        calendar_failed = False
        saved_events, workday_events = workday_events, []
        now += timedelta(minutes=5)
        await entry.runtime_data.async_refresh()
        assert before_vat(hass) == pytest.approx(0.33)
        assert float(hass.states.get(IMPORT_PRICE).state) == pytest.approx(0.4092)
        assert current_dispatch(hass)["buy_eur_per_kwh"] == pytest.approx(0.4092)
        assert caplog.text.count("Workday calendar calendar.workdays recovered") == 1

        hass.states.async_set("calendar.workdays", STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        assert hass.states.get(IMPORT_PRICE).state == STATE_UNKNOWN
        assert hass.states.get(PRICES).state == STATE_UNKNOWN
        assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
        assert float(hass.states.get(EXPORT_COMPENSATION).state) == pytest.approx(0.27)
        assert caplog.text.count("Workday calendar calendar.workdays failed:") == 2
        hass.states.async_set("calendar.workdays", "on")
        await hass.async_block_till_done()
        assert before_vat(hass) == pytest.approx(0.33)
        assert caplog.text.count("Workday calendar calendar.workdays recovered") == 2
        workday_events = saved_events

        calls_before_reload = prices_called.copy()
        hass.states.async_set("calendar.workdays", STATE_UNAVAILABLE)
        caplog.clear()
        assert await hass.config_entries.async_reload(entry.entry_id)
        # Reloading clears in-memory retry backoff and does not warn on an unready calendar.
        assert "Workday calendar calendar.workdays failed:" not in caplog.text
        assert "Dispatch unavailable" not in caplog.text
        assert prices_called == [*calls_before_reload, "2026-12-07"]
        for entity in (PRICES, IMPORT_PRICE, STRATEGY, BACKUP_RUNTIME, TIME_TO_FULL):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        workday_events = []
        hass.states.async_set("calendar.workdays", "on")
        await hass.async_block_till_done()
        assert hass.states.get(PRICES).state == feed_timestamp
        assert before_vat(hass) == pytest.approx(0.33)
        workday_events = saved_events

        now = FIRST + timedelta(hours=3)
        with patch.object(entry.runtime_data, "async_refresh", new_callable=AsyncMock):
            await schedule.call_args.args[1](now)
        for entity in (IMPORT_PRICE, EXPORT_COMPENSATION, EXPORT_LOSS):
            assert hass.states.get(entity).state == STATE_UNKNOWN

        monkeypatch.setattr(dt_util, "utcnow", lambda: FIRST + timedelta(minutes=10))

        original_data = dict(entry.data)
        options = hass.config_entries.options
        options_view = OptionManagerFlowIndexView(options)
        form = await options.async_init(entry.entry_id)
        fields = {
            field["name"]: field.get("description", {}).get("suggested_value")
            for field in options_view._prepare_result_json(form)["data_schema"]
        }
        assert fields == {
            **settings,
            "buy_fee": 0,
            "full_charge_interval_days": 0,
            "backup_solar": True,
            "backup_minimum_soc": None,
        }
        changed_settings = {
            **settings,
            "minimum_soc": 1.5,
            "backup_minimum_soc": 35,
            "backup_solar": False,
            "terminal_soc": 2.5,
            "full_charge_interval_days": 0,
            "tax": 0.02,
            "day_transfer": 0.06,
            "vat_percent": 25,
            "sell_fee": 0.04,
        }
        invalid_options = await options.async_configure(
            form["flow_id"], {**changed_settings, "terminal_soc": 1}
        )
        assert invalid_options["errors"] == {"terminal_soc": "terminal_below_minimum"}
        invalid_interval = await options.async_configure(
            form["flow_id"], {**changed_settings, "full_charge_interval_days": 1.5}
        )
        assert invalid_interval["errors"] == {
            "full_charge_interval_days": "full_charge_interval_not_whole"
        }
        assert entry.options["minimum_soc"] == 0
        assert entry.options["terminal_soc"] == 0
        await options.async_configure(form["flow_id"], changed_settings)
        await hass.async_block_till_done()
        assert entry.data == original_data
        assert entry.options == {**changed_settings, "buy_fee": 0}
        minimum_soc = hass.states.get(MINIMUM_SOC)
        assert float(minimum_soc.state) == 1.5
        assert minimum_soc.attributes["configured_minimum_soc"] == 1.5
        assert minimum_soc.attributes["low_cell_discharge_floor"] == 0
        assert hass.states.get(DISPATCH_PLAN).attributes["terminal_target_soc"] == 2.5
        assert before_vat(hass) == pytest.approx(0.10)
        assert float(hass.states.get(IMPORT_PRICE).state) == pytest.approx(0.125)
        assert float(hass.states.get(EXPORT_COMPENSATION).state) == pytest.approx(-0.02)
        assert hass.states.get(EXPORT_LOSS).state == STATE_ON
        with (
            monkeypatch.context() as clock,
            patch.object(entry.runtime_data, "async_refresh", new_callable=AsyncMock),
        ):
            # The preceding slot's 4-cent spot price exactly matches the new fee.
            clock.setattr(dt_util, "utcnow", lambda: FIRST - timedelta(hours=1))
            await schedule.call_args.args[1](dt_util.utcnow())
            assert hass.states.get(EXPORT_LOSS).state == STATE_OFF
            assert float(hass.states.get(EXPORT_COMPENSATION).state) == 0
            clock.setattr(dt_util, "utcnow", lambda: FIRST)
            await schedule.call_args.args[1](FIRST)
        assert current_dispatch(hass)["buy_eur_per_kwh"] == pytest.approx(0.125)

        # Frequent, valid telemetry must leave the current dispatch unchanged.
        active_data = entry.runtime_data.data
        for pv, soc in ((1000, 0.1), (2000, 0.2), (3000, 1)):
            publish_pv(pv)
            hass.states.async_set("sensor.battery", soc, {"unit_of_measurement": "%"})
            await hass.async_block_till_done()
            assert entry.runtime_data.data is active_data

        now = FIRST + timedelta(minutes=14)
        monkeypatch.setattr(dt_util, "utcnow", lambda: now)
        publish_pv(1000)
        now += timedelta(seconds=30)
        publish_pv(3, "kW")
        now = FIRST + timedelta(minutes=15)
        publish_pv(3, "kW")
        assert list(schedule.call_args.kwargs["minute"]) == list(range(0, 60, 5))
        assert schedule.call_args.kwargs["second"] == 0
        await schedule.call_args.args[1](now)
        plan = hass.states.get(DISPATCH_PLAN).attributes["plan"]
        assert plan[0]["battery_charge_kw"] == 5
        assert plan[0]["start"] == now.isoformat()
        # For an hourly price, the 2 kW meter average covers only 15 of 45 minutes.
        assert plan[0]["pv_kw"] == pytest.approx(2 / 3, abs=0.0001)
        assert plan[1]["pv_kw"] == 0
        assert plan[1]["battery_discharge_kw"] > 0.5
        # Backup solar was turned off in Options; the dispatch still uses live PV.
        assert float(hass.states.get(BACKUP_RUNTIME).state) == 0
        # At 5 kW, the two-hour top-off allowance is longer than the nominal 1% refill.
        assert float(hass.states.get(TIME_TO_FULL).state) == pytest.approx(
            9.8 / 0.96 / 5 + 2
        )
        now += timedelta(minutes=5)
        await schedule.call_args.args[1](now)
        assert current_dispatch(hass)["start"] == now.isoformat()
        assert current_dispatch(hass)["pv_kw"] == 0

        hass.states.async_set("sensor.battery", "40", {"unit_of_measurement": "%"})
        monkeypatch.setattr(dt_util, "utcnow", lambda: FIRST + timedelta(hours=1))
        await entry.runtime_data.async_refresh()
        assert current_dispatch(hass)["battery_discharge_kw"] > 0
        # Reaching the discharge floor mid-slot leaves the published plan intact;
        # the inverter stops at target SOC, and the next refresh plans without discharge.
        active_plan = entry.runtime_data.data.plan
        hass.states.async_set("sensor.battery", "1.5", {"unit_of_measurement": "%"})
        await hass.async_block_till_done()
        assert entry.runtime_data.data.plan is active_plan
        await entry.runtime_data.async_refresh()
        assert hass.states.get(STRATEGY).state == "passthrough"
        assert current_dispatch(hass)["battery_discharge_kw"] == 0
        # The target level is refilled in the cheaper hour after the peak.
        refill = hass.states.get(DISPATCH_PLAN).attributes["plan"][1]
        assert refill["strategy"] == "import"
        assert refill["end_soc"] == pytest.approx(2.5)
        monkeypatch.setattr(dt_util, "utcnow", lambda: FIRST + timedelta(minutes=10))
        hass.states.async_set("sensor.battery", "1", {"unit_of_measurement": "%"})

        reconfigure = await flow.async_init(
            "grid_optimizer",
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        assert reconfigure["step_id"] == "reconfigure"
        schema = view._prepare_result_json(reconfigure)["data_schema"]
        load_picker = next(field for field in schema if field["name"] == "load")
        assert load_picker["required"]
        assert load_picker["description"]["suggested_value"] == LOAD_SOURCE
        flow_id = reconfigure["flow_id"]
        optional_form = await flow.async_configure(flow_id, required_inputs)
        assert optional_form["step_id"] == "optional_sources"
        reconfigure_sections = view._prepare_result_json(optional_form)["data_schema"]
        assert all(section["expanded"] is True for section in reconfigure_sections)
        schema = [
            field for section in reconfigure_sections for field in section["schema"]
        ]
        heat_picker = next(field for field in schema if field["name"] == "heat_power")
        assert heat_picker["description"]["suggested_value"] == HEAT_SOURCE
        weather_picker = next(field for field in schema if field["name"] == "weather")
        assert weather_picker["description"]["suggested_value"] == WEATHER
        outdoor_picker = next(
            field for field in schema if field["name"] == "outdoor_temperature"
        )
        assert outdoor_picker["description"]["suggested_value"] == OUTDOOR
        heating_picker = next(
            field for field in schema if field["name"] == "heating_energy"
        )
        assert heating_picker["description"]["suggested_value"] == HEATING_METER
        irradiance_picker = next(
            field for field in schema if field["name"] == "solar_irradiance"
        )
        assert irradiance_picker["description"]["suggested_value"] == IRRADIANCE
        pv_picker = next(field for field in schema if field["name"] == "pv_power")
        assert pv_picker["description"]["suggested_value"] == PV_POWER
        hass.states.async_set(BATTERY_HEALTH, "80", {"unit_of_measurement": PERCENTAGE})
        battery_form = await flow.async_configure(
            flow_id,
            group_optional(
                {
                    **{
                        key: value
                        for key, value in optional_inputs.items()
                        if key not in {"workday_calendar", "weather"}
                    },
                    "battery_health": BATTERY_HEALTH,
                }
            ),
        )
        assert battery_form["last_step"] is True
        assert {
            field["name"]
            for field in view._prepare_result_json(battery_form)["data_schema"]
        }.isdisjoint({"minimum_soc", "terminal_soc"})
        changed = await flow.async_configure(
            flow_id, {**limits, "capacity": 12, "export_kw": 0}
        )
        assert changed["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        assert "workday_calendar" not in entry.data
        assert "weather" not in entry.data
        assert entry.data["load"] == LOAD_SOURCE
        assert entry.options == {**changed_settings, "buy_fee": 0}
        assert float(hass.states.get(MINIMUM_SOC).state) == 1.5
        assert hass.states.get(DISPATCH_PLAN).attributes["terminal_target_soc"] == 2.5
        assert before_vat(hass) == pytest.approx(0.10)
        (reloaded_service,) = dr.async_entries_for_config_entry(devices, entry.entry_id)
        assert reloaded_service.id == service.id
        assert reloaded_service.name == entry.title == "Grid Optimizer"
        assert (
            hass.states.get(DISPATCH_PLAN).attributes["plan"][1]["grid_export_kw"] == 0
        )
        capacity = hass.states.get(EFFECTIVE_CAPACITY)
        assert float(capacity.state) == pytest.approx(9.6)
        assert capacity.attributes["rated_capacity_kwh"] == 12
        assert current_dispatch(hass)["end_soc"] == pytest.approx(
            2.5 + 100 / (0.95 * 9.6), abs=0.001
        )

        # Mid-slot sensor blips do not withdraw the published plan; missing SOC takes
        # effect on refresh and recovers immediately once valid again.
        active_plan = entry.runtime_data.data.plan
        hass.states.async_set("sensor.battery", STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        assert entry.runtime_data.data.plan is active_plan
        await entry.runtime_data.async_refresh()
        assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
        assert hass.states.get(BACKUP_RUNTIME).state == STATE_UNKNOWN
        assert hass.states.get(TIME_TO_FULL).state == STATE_UNKNOWN
        assert before_vat(hass) == pytest.approx(0.10)
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert hass.states.get(PRICES).state == STATE_UNAVAILABLE

        # Recreate the service if its device registry entry is missing on reload,
        # without waiting for unready inputs at startup.
        for sensor in sensors:
            entities.async_update_entity(sensor.entity_id, device_id=None)
        devices.async_remove_device(service.id)
        hass.states.async_set(BATTERY_HEALTH, "0", {"unit_of_measurement": PERCENTAGE})
        hass.states.async_set(LOAD_SOURCE, "invalid", {"unit_of_measurement": "W"})
        caplog.clear()
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
        assert hass.states.get(EFFECTIVE_CAPACITY).state == STATE_UNKNOWN
        assert "Dispatch unavailable" not in caplog.text
        (recreated_service,) = dr.async_entries_for_config_entry(
            devices, entry.entry_id
        )
        assert entities.async_get(STRATEGY).device_id == recreated_service.id

        hass.states.async_set(BATTERY_HEALTH, "80", {"unit_of_measurement": PERCENTAGE})
        hass.states.async_set("sensor.battery", "1", {"unit_of_measurement": "%"})
        hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).state == "import"
        assert "Dispatch unavailable" not in caplog.text
        assert "Dispatch recovered" not in caplog.text

        assert await hass.config_entries.async_unload(entry.entry_id)
        hass.states.async_set(BATTERY_HEALTH, "0", {"unit_of_measurement": PERCENTAGE})
        hass.states.async_set("sensor.battery", "0", {"unit_of_measurement": "%"})
        caplog.clear()
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert "Dispatch unavailable" not in caplog.text
        assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
        assert hass.states.get(EFFECTIVE_CAPACITY).state == STATE_UNKNOWN
        assert hass.states.get(BACKUP_RUNTIME).state == STATE_UNKNOWN
        assert hass.states.get(TIME_TO_FULL).state == STATE_UNKNOWN
        assert before_vat(hass) == pytest.approx(0.10)

        await entry.runtime_data.async_refresh()
        assert "Dispatch unavailable" in caplog.text

        hass.states.async_set(
            BATTERY_HEALTH, "60.5", {"unit_of_measurement": PERCENTAGE}
        )
        hass.states.async_set("sensor.battery", "1", {"unit_of_measurement": "%"})
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).state != STATE_UNKNOWN
        assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == pytest.approx(7.26)
        now = FIRST + timedelta(minutes=15)
        monkeypatch.setattr(dt_util, "utcnow", lambda: now)
        await schedule.call_args.args[1](now)
        assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == pytest.approx(7.26)
        assert caplog.text.count("Dispatch recovered") == 1

        # Invalid battery health marks capacity, duration estimates, and dispatch unknown;
        # >100% SOH clamps cleanly.
        for invalid, unit in (
            (STATE_UNAVAILABLE, PERCENTAGE),
            ("0", PERCENTAGE),
            ("125", PERCENTAGE),
            ("nan", PERCENTAGE),
            ("80", "kWh"),
        ):
            hass.states.async_set(
                BATTERY_HEALTH, invalid, {"unit_of_measurement": unit}
            )
            await entry.runtime_data.async_refresh()
            for entity in (
                EFFECTIVE_CAPACITY,
                STRATEGY,
                DISPATCH_PLAN,
                PLANNED_IMPORTS,
                PLANNED_EXPORTS,
                BACKUP_RUNTIME,
                TIME_TO_FULL,
            ):
                assert hass.states.get(entity).state == STATE_UNKNOWN
            assert before_vat(hass) == pytest.approx(0.10)

        for valid_soh in ("102", "100"):
            hass.states.async_set(
                BATTERY_HEALTH, valid_soh, {"unit_of_measurement": PERCENTAGE}
            )
            await entry.runtime_data.async_refresh()
            assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == 12
            assert hass.states.get(STRATEGY).state == "import"

        now = FIRST + timedelta(minutes=15)
        monkeypatch.setattr(dt_util, "utcnow", lambda: now)
        initial_data = entry.runtime_data.data
        publish_heating("10000")
        publish_irradiance("200")
        hass.states.async_set(LOAD_SOURCE, "1", {"unit_of_measurement": "kW"})
        now = FIRST + timedelta(minutes=20)
        publish_irradiance("200")  # Same-state report keeps the reading fresh.
        hass.states.async_set(HEAT_SOURCE, "6", {"unit_of_measurement": "kW"})
        now = FIRST + timedelta(minutes=25)
        publish_irradiance("800")
        hass.states.async_set(LOAD_SOURCE, "4", {"unit_of_measurement": "kW"})
        hass.states.async_set(OUTDOOR, "-5", {"unit_of_measurement": "°C"})
        now = FIRST + timedelta(minutes=30)
        publish_heating("10.25", "kWh")
        publish_irradiance(STATE_UNAVAILABLE)
        hass.states.async_set(LOAD_SOURCE, "3000", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        assert entry.runtime_data.data is initial_data
        assert (
            entry.runtime_data._load.heating[
                (FIRST + timedelta(minutes=15)).timestamp()
            ]
            == 1
        )
        assert entry.runtime_data._load.samples[-1][3] == -5
        assert entry.runtime_data._load.samples[-1][4] == pytest.approx(0.4)
        assert entry.runtime_data._load.samples[-1][-1] == 4
        publish_irradiance("0")

        now = FIRST + timedelta(minutes=40)
        await entry.runtime_data.async_refresh()
        assert float(hass.states.get(LOAD_FORECAST).state) == 3000
        assert current_dispatch(hass)["load_kw"] == 2.25
        now = FIRST + timedelta(minutes=45)
        await entry.runtime_data.async_refresh()

        def next_day_load():
            return {
                row["datetime"]: row["watts"]
                for row in hass.states.get(LOAD_FORECAST).attributes["forecast"]
            }

        assert next_day_load()["2026-12-08T08:15:00+02:00"] == 2000
        assert next_day_load()["2026-12-08T08:30:00+02:00"] == 3000
        deviation = hass.states.get(LOAD_DEVIATION)
        assert float(deviation.state) == pytest.approx(1000)
        assert deviation.attributes["unit_of_measurement"] == "W"
        assert deviation.attributes["device_class"] == "power"
        assert deviation.attributes["measured_load_w"] == pytest.approx(3000)
        assert deviation.attributes["forecast_load_w"] == pytest.approx(2000)
        assert deviation.attributes["window_start"] == "2026-12-07T08:30:00+02:00"
        assert deviation.attributes["window_end"] == "2026-12-07T08:45:00+02:00"
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert float(hass.states.get(LOAD_DEVIATION).state) == pytest.approx(1000)
        assert (
            entry.runtime_data._load.heating[
                (FIRST + timedelta(minutes=15)).timestamp()
            ]
            == 1
        )
        assert any(sample[-1] == 4 for sample in entry.runtime_data._load.samples)
        assert any(
            sample[4] == pytest.approx(0.4)
            for sample in entry.runtime_data._load.samples
        )
        assert next_day_load()["2026-12-08T08:15:00+02:00"] == 2000
        assert next_day_load()["2026-12-08T08:30:00+02:00"] == 3000

        hass.states.async_set(HEAT_SOURCE, "6", {"unit_of_measurement": "kWh"})
        await entry.runtime_data.async_refresh()
        assert entry.runtime_data._heat_kw() is None
        for entity in (
            HEAT_FORECAST,
            LOAD_FORECAST,
            LOAD_DEVIATION,
            STRATEGY,
            BACKUP_RUNTIME,
            TIME_TO_FULL,
        ):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        # Small negative standby drift within ±50 W clamps to 0 W; larger negative is rejected.
        hass.states.async_set(HEAT_SOURCE, "-15", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        assert entry.runtime_data._heat_kw() == 0
        assert float(hass.states.get(HEAT_FORECAST).state) == 0
        assert hass.states.get(STRATEGY).state != STATE_UNKNOWN
        hass.states.async_set(HEAT_SOURCE, "-3000", {"unit_of_measurement": "W"})
        await entry.runtime_data.async_refresh()
        assert entry.runtime_data._heat_kw() is None
        assert hass.states.get(HEAT_FORECAST).state == STATE_UNKNOWN
        assert hass.states.get(LOAD_FORECAST).state == STATE_UNKNOWN
        hass.states.async_set(HEAT_SOURCE, "6000", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()

        publish_heating("10.25", "kW")
        await entry.runtime_data.async_refresh()
        assert hass.states.get(STRATEGY).state != STATE_UNKNOWN
        assert entry.runtime_data._load.heating
        publish_heating("10.25", "kWh")

        hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "kWh"})
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).state != STATE_UNKNOWN
        await entry.runtime_data.async_refresh()
        for entity in (STRATEGY, BACKUP_RUNTIME, TIME_TO_FULL):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        assert next_day_load()["2026-12-08T08:15:00+02:00"] == 2000

        new_load = "sensor.replacement_load"
        hass.states.async_set(new_load, "2.5", {"unit_of_measurement": "kW"})
        reconfigure = await flow.async_init(
            "grid_optimizer",
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        flow_id = reconfigure["flow_id"]
        await flow.async_configure(flow_id, {**required_inputs, "load": new_load})
        await flow.async_configure(
            flow_id,
            group_optional(
                {
                    **{
                        key: value
                        for key, value in optional_inputs.items()
                        if key != "outdoor_temperature"
                    },
                    "battery_health": BATTERY_HEALTH,
                }
            ),
        )
        changed = await flow.async_configure(
            flow_id, {**limits, "capacity": 12, "export_kw": 0}
        )
        assert changed["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        assert entry.data["load"] == new_load
        assert not entry.runtime_data._load.heating
        assert "outdoor_temperature" not in entry.data
        assert float(hass.states.get(MINIMUM_SOC).state) == 1.5
        assert current_dispatch(hass)["load_kw"] == 2.5
        assert float(hass.states.get(LOAD_FORECAST).state) == 2500
        assert next_day_load()["2026-12-08T08:15:00+02:00"] == 2500

        # Only the heating meter reveals the cold-weather response in this history.
        next_hour = FIRST + timedelta(hours=1)
        for weeks in range(1, 8):
            at = next_hour - timedelta(weeks=weeks)
            for offset, temperature in ((0, 0), (3, 16)):
                for quarter in range(4):
                    sample = (
                        at - timedelta(days=offset) + timedelta(minutes=15 * quarter)
                    )
                    entry.runtime_data._load.samples.append(
                        (
                            sample.timestamp(),
                            4,
                            True,
                            temperature,
                            0.0,
                            None,
                        )
                    )
                    entry.runtime_data._load.heating[sample.timestamp()] = (
                        18 - temperature
                    ) / 5
        entry.runtime_data._load.samples.sort(key=lambda sample: sample[0])
        await entry.runtime_data.async_refresh()
        published = next_day_load()
        weather_adjusted = (
            sum(
                published[f"2026-12-07T09:{minute:02}:00+02:00"]
                for minute in (0, 15, 30, 45)
            )
            / 4000
        )
        assert weather_adjusted > 4.1
        assert hass.states.get(DISPATCH_PLAN).attributes["plan"][1][
            "load_kw"
        ] == pytest.approx(weather_adjusted, abs=0.001)
        # A temporary dropout on the cumulative heating meter preserves paired history.
        publish_heating(STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        assert hass.states.get(DISPATCH_PLAN).attributes["plan"][1][
            "load_kw"
        ] == pytest.approx(weather_adjusted, abs=0.001)
        publish_heating("10.25", "kWh")
        await hass.async_block_till_done()
        await schedule.call_args.args[1](now)
        assert hass.states.get(DISPATCH_PLAN).attributes["plan"][1][
            "load_kw"
        ] == pytest.approx(weather_adjusted, abs=0.001)

        form = await options.async_init(entry.entry_id)
        fields = {
            field["name"]: field["description"]["suggested_value"]
            for field in options_view._prepare_result_json(form)["data_schema"]
        }
        assert fields == {**changed_settings, "buy_fee": 0}

        current_data = entry.runtime_data.data
        hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        assert entry.runtime_data.data is current_data
        hass.states.async_set(new_load, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        assert entry.runtime_data.data is current_data
        await entry.runtime_data.async_refresh()
        assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
        assert float(hass.states.get(MINIMUM_SOC).state) == 1.5

        # Enabling maintenance without a recorded full charge is due immediately.
        now = FIRST + timedelta(hours=1, minutes=5)
        hass.states.async_set(new_load, "2500", {"unit_of_measurement": "W"})
        form = await options.async_init(entry.entry_id)
        await options.async_configure(
            form["flow_id"], {**changed_settings, "full_charge_interval_days": 14}
        )
        await hass.async_block_till_done()
        plan = hass.states.get(DISPATCH_PLAN).attributes
        # The full charge may finish in any slot; the end reserve stays unchanged.
        assert plan["terminal_target_soc"] == 2.5
        assert plan["plan"][0]["strategy"] == "import"
        deadline = (now + timedelta(days=1)).isoformat()
        assert plan["maintenance_deadline"] == deadline
        assert plan["maintenance_top_off_minutes"] == 120
        assert plan["early_full_charge"] is False
        # A full charge that can't finish within the known prices has no cost to learn.
        assert entry.runtime_data.full_charge._full_charge_costs == []
        assert hass.states.get(LAST_FULL).state == STATE_UNKNOWN
        before_meter_update = entry.runtime_data.data
        hass.states.async_set(BATTERY_POWER, "2000", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        assert entry.runtime_data.data is before_meter_update
        now += timedelta(minutes=5)
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert (
            hass.states.get(DISPATCH_PLAN).attributes["maintenance_deadline"]
            == deadline
        )

        # A real full charge, even with dispatch unavailable, resets the interval.
        delivery_start = FIRST + timedelta(days=1)
        now = delivery_start + timedelta(minutes=10)
        hass.states.async_set(new_load, STATE_UNAVAILABLE)
        hass.states.async_set("sensor.battery", "100", {"unit_of_measurement": "%"})
        await entry.runtime_data.async_refresh()
        assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
        assert datetime.fromisoformat(hass.states.get(LAST_FULL).state) == now
        full_at = now

        now += timedelta(minutes=5)
        hass.states.async_set(new_load, "2500", {"unit_of_measurement": "W"})
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert datetime.fromisoformat(hass.states.get(LAST_FULL).state) == full_at
        hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
        await entry.runtime_data.async_refresh()
        plan = hass.states.get(DISPATCH_PLAN).attributes
        assert plan["terminal_target_soc"] == 2.5
        assert plan["maintenance_deadline"] is None
        assert plan["maintenance_top_off_minutes"] is None

        now = delivery_start + timedelta(hours=1)
        hass.states.async_set("sensor.battery", "24", {"unit_of_measurement": "%"})
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert current_dispatch(hass)["battery_discharge_kw"] > 0
        assert hass.states.get(STRATEGY).attributes["discharge_floor"] == 2

        # SOH updates take effect on refresh without aborting the active recommendation.
        hass.states.async_set(BATTERY_HEALTH, "80", {"unit_of_measurement": "%"})
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).state != STATE_UNAVAILABLE
        await entry.runtime_data.async_refresh()
        assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == pytest.approx(9.6)
        assert current_dispatch(hass)["battery_discharge_kw"] > 0
        hass.states.async_set(BATTERY_HEALTH, "100", {"unit_of_measurement": "%"})
        await entry.runtime_data.async_refresh()
        assert current_dispatch(hass)["battery_discharge_kw"] > 0

        before_voltage_change = entry.runtime_data.data
        hass.states.async_set(CELL_VOLTAGE, "3.21", {"unit_of_measurement": "V"})
        await hass.async_block_till_done()
        assert entry.runtime_data.data is before_voltage_change

        # Mid-slot unreadable cell voltage keeps the active plan until refresh, while
        # immediately marking the discharge floor unknown.
        hass.states.async_set(CELL_VOLTAGE, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        assert entry.runtime_data.data is before_voltage_change
        assert hass.states.get(MINIMUM_SOC).state == STATE_UNKNOWN
        assert "low_cell_discharge_floor" not in hass.states.get(MINIMUM_SOC).attributes
        await entry.runtime_data.async_refresh()
        for entity in (STRATEGY, BACKUP_RUNTIME, TIME_TO_FULL, MINIMUM_SOC):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        hass.states.async_set(CELL_VOLTAGE, "3.21", {"unit_of_measurement": "V"})
        await hass.async_block_till_done()
        assert float(hass.states.get(MINIMUM_SOC).state) == 1.5
        assert current_dispatch(hass)["battery_discharge_kw"] > 0
        before_voltage_change = entry.runtime_data.data

        # Low cell voltage latches reported empty without withdrawing the active plan;
        # the next refresh plans with the configured minimum above that point.
        hass.states.async_set(CELL_VOLTAGE, "2.95", {"unit_of_measurement": "V"})
        await hass.async_block_till_done()
        minimum_soc = hass.states.get(MINIMUM_SOC)
        assert float(minimum_soc.state) == pytest.approx(25.14)
        assert minimum_soc.attributes["configured_minimum_soc"] == 1.5
        assert minimum_soc.attributes["low_cell_discharge_floor"] == 24
        assert entry.runtime_data.data is before_voltage_change
        await entry.runtime_data.async_refresh()
        plan = hass.states.get(DISPATCH_PLAN).attributes
        assert plan["plan"][0]["battery_discharge_kw"] == 0
        assert plan["maintenance_deadline"] is None
        assert plan["terminal_target_soc"] == pytest.approx(25.9)
        assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == 12

        hass.states.async_set(CELL_VOLTAGE, STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        for entity in (STRATEGY, BACKUP_RUNTIME, TIME_TO_FULL, MINIMUM_SOC):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        assert hass.states.get(PRICES).state != STATE_UNAVAILABLE

        hass.states.async_set(CELL_VOLTAGE, "3.2", {"unit_of_measurement": "V"})
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert float(hass.states.get(MINIMUM_SOC).state) == pytest.approx(25.14)
        assert current_dispatch(hass)["battery_discharge_kw"] == 0

        # The explicit backup floor is the inverter's reported cutoff (35%, not 50.6%).
        hass.states.async_set("sensor.battery", "45", {"unit_of_measurement": "%"})
        await entry.runtime_data.async_refresh()
        assert float(hass.states.get(BACKUP_RUNTIME).state) > 0

        hass.states.async_set("sensor.battery", "100", {"unit_of_measurement": "%"})
        await hass.async_block_till_done()
        minimum_soc = hass.states.get(MINIMUM_SOC)
        assert float(minimum_soc.state) == 1.5
        assert minimum_soc.attributes["low_cell_discharge_floor"] == 0

        # Simulate repeated fireplace use and check the adjusted quarters reach the solver.
        quarter = timedelta(minutes=15)
        history = entry.runtime_data._load.samples
        for day in range(2, 16):
            start = now - timedelta(days=day) - 3 * quarter
            for i, heat in enumerate((0, 0, 1, 3, 6, 3, 1, 0, 0, 0, 0)):
                at = start + i * quarter
                heat = heat if day % 2 else 0
                history.append(
                    (
                        at.timestamp(),
                        4 - 0.35 * heat,
                        at.weekday() < 5,
                        None,
                        None,
                        heat,
                    )
                )
        history.append(((now - quarter).timestamp(), 3.65, True, None, None, 1))
        history.sort(key=lambda sample: sample[0])
        hass.states.async_set(HEAT_SOURCE, "3000", {"unit_of_measurement": "W"})
        await entry.runtime_data.async_refresh()
        warm = next_day_load()
        hour_keys = [
            f"2026-12-08T09:{minute:02}:00+02:00" for minute in (0, 15, 30, 45)
        ]
        heat = hass.states.get(HEAT_FORECAST)
        assert float(heat.state) == 3000
        assert heat.attributes["forecast"][:4] == [
            {"datetime": start, "watts": watts}
            for start, watts in zip(hour_keys, (3000, 6000, 3000, 1000), strict=True)
        ]
        warm_average = sum(warm[key] for key in hour_keys) / 4000
        assert current_dispatch(hass)["load_kw"] == pytest.approx(
            warm_average, abs=0.001
        )

        hass.states.async_set(HEAT_SOURCE, STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        heat = hass.states.get(HEAT_FORECAST)
        assert heat.state == STATE_UNKNOWN
        assert "forecast" not in heat.attributes
        for entity in (LOAD_FORECAST, STRATEGY, BACKUP_RUNTIME, TIME_TO_FULL):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        hass.states.async_set(HEAT_SOURCE, "0", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        fallback = next_day_load()
        assert warm[hour_keys[1]] < fallback[hour_keys[1]] - 1000
        assert warm[hour_keys[0]] == fallback[hour_keys[0]]
        assert (
            warm["2026-12-09T09:15:00+02:00"] == fallback["2026-12-09T09:15:00+02:00"]
        )

        issues = ir.async_get(hass)
        issue_id = f"nordpool_source_{entry.entry_id}"
        hass.config_entries.async_update_entry(nordpool, data={"areas": ["EE"]})
        fetches = prices_called.copy()
        await entry.runtime_data.async_refresh()
        assert prices_called == fetches
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert hass.states.get(EXPORT_LOSS).state == STATE_UNAVAILABLE
        assert (
            issues.async_get_issue("grid_optimizer", issue_id).translation_key
            == "nordpool_area_invalid"
        )
        hass.config_entries.async_update_entry(nordpool, data={"areas": [AREA]})
        await entry.runtime_data.async_refresh()
        assert issues.async_get_issue("grid_optimizer", issue_id) is None
        assert hass.states.get(STRATEGY).state != STATE_UNAVAILABLE

        now = delivery_start + timedelta(days=2, hours=6, minutes=10)
        prices_failed = True
        await entry.runtime_data.async_refresh()
        assert not entry.runtime_data.last_update_success
        assert (
            entry.runtime_data.last_exception.translation_key == "market_update_failed"
        )
        assert hass.states.get(PRICES).state == STATE_UNAVAILABLE
        assert issues.async_get_issue("grid_optimizer", issue_id) is None

        prices_failed = False
        await entry.runtime_data.async_refresh()
        assert (
            entry.runtime_data.last_exception.translation_key == "market_prices_missing"
        )
        assert hass.states.get(PRICES).state == STATE_UNAVAILABLE
        assert issues.async_get_issue("grid_optimizer", issue_id) is None

        full_market = True
        # Move past the retry delay from the previous empty response.
        now += timedelta(minutes=30)
        with patch.object(
            entry.runtime_data,
            "_async_forecast",
            side_effect=ValueError("Forecast failed"),
        ):
            await entry.runtime_data.async_refresh()
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert datetime.fromisoformat(hass.states.get(PRICES).state) == now
        assert len(hass.states.get(PRICES).attributes["prices"]) == 48
        assert hass.states.get(IMPORT_PRICE).state != STATE_UNAVAILABLE

        await entry.runtime_data.async_refresh()
        assert entry.runtime_data.last_update_success
        assert hass.states.get(STRATEGY).state != STATE_UNAVAILABLE

        now = now.replace(minute=45)
        await entry.runtime_data.async_refresh()
        price = entry.runtime_data.market_data.data.current_price
        assert price is not None
        initial_data = entry.runtime_data.data
        publish_grid("100", "200")
        now += timedelta(minutes=15)
        publish_grid("100.25", "200")
        await hass.async_block_till_done()
        assert entry.runtime_data.data is initial_data
        hass.states.async_set(new_load, STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        for entity in (
            STRATEGY,
            PLANNED_IMPORTS,
            PLANNED_EXPORTS,
            BACKUP_RUNTIME,
            TIME_TO_FULL,
        ):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        assert hass.states.get(LOAD_FORECAST).state != STATE_UNKNOWN
        for sensor, period_reset in (
            (DAILY_SAVINGS, "2026-12-10T00:00:00+02:00"),
            (MONTHLY_SAVINGS, "2026-12-01T00:00:00+02:00"),
        ):
            savings = hass.states.get(sensor)
            assert savings.attributes["device_class"] == "monetary"
            assert savings.attributes["unit_of_measurement"] == "EUR"
            assert savings.attributes["state_class"] == "total"
            assert savings.attributes["last_reset"] == period_reset
            assert "window_hours" not in savings.attributes
            assert savings.attributes["covered_hours"] == 0.25
            assert savings.attributes["import_cost"] == pytest.approx(
                round(0.25 * price.buy, 4)
            )
            assert savings.attributes["export_revenue"] == 0
            assert float(savings.state) == round((2.5 - 1) * 0.25 * price.buy, 2)
        daily = hass.states.get(DAILY_SAVINGS).state
        assert await hass.config_entries.async_unload(entry.entry_id)
        hass.states.async_remove(HEAT_SOURCE)
        hass.states.async_set(BATTERY_HEALTH, STATE_UNAVAILABLE)
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert hass.states.get(DAILY_SAVINGS).state == daily
        assert hass.states.get(DAILY_SAVINGS).attributes["covered_hours"] == 0.25
        for entity in (
            HEAT_FORECAST,
            LOAD_FORECAST,
            LOAD_DEVIATION,
            EFFECTIVE_CAPACITY,
            STRATEGY,
            BACKUP_RUNTIME,
            TIME_TO_FULL,
        ):
            assert hass.states.get(entity).state == STATE_UNKNOWN

        hass.states.async_set(HEAT_SOURCE, "0", {"unit_of_measurement": "kWh"})
        await hass.async_block_till_done()
        assert hass.states.get(HEAT_FORECAST).state == STATE_UNKNOWN

        # Optional inputs that come online after startup activate immediately without
        # waiting for the 5-minute refresh or logging dispatch warnings.
        caplog.clear()
        hass.states.async_set(HEAT_SOURCE, "0", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        heat = hass.states.get(HEAT_FORECAST)
        assert float(heat.state) == 0
        assert heat.attributes["forecast"][0]["watts"] == 0
        assert hass.states.get(LOAD_FORECAST).state != STATE_UNKNOWN
        for entity in (STRATEGY, BACKUP_RUNTIME, TIME_TO_FULL):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        assert "Dispatch unavailable" not in caplog.text

        current_data = entry.runtime_data.data
        hass.states.async_set(HEAT_SOURCE, "1", {"unit_of_measurement": "kW"})
        await hass.async_block_till_done()
        assert entry.runtime_data.data is current_data

        assert await hass.config_entries.async_unload(entry.entry_id)
        forward_setups = hass.config_entries.async_forward_entry_setups

        async def forward_with_recovered_inputs(config_entry, platforms):
            assert config_entry.runtime_data.data.effective_capacity is None
            assert config_entry.runtime_data.data.plan is None
            hass.states.async_set(BATTERY_HEALTH, "100", {"unit_of_measurement": "%"})
            hass.states.async_set(new_load, "2500", {"unit_of_measurement": "W"})
            await forward_setups(config_entry, platforms)

        with patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            forward_with_recovered_inputs,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert float(hass.states.get(HEAT_FORECAST).state) == 1000
        assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == 12
        assert hass.states.get(STRATEGY).state != STATE_UNKNOWN

        # At local midnight (22:00 UTC in Tallinn), daily savings reset to 0 EUR
        # while monthly savings retain the settled December total.
        now = datetime(2026, 12, 10, 22, 0, tzinfo=UTC)
        await entry.runtime_data.async_refresh()
        daily_reset = hass.states.get(DAILY_SAVINGS)
        assert float(daily_reset.state) == 0.0
        assert daily_reset.attributes["covered_hours"] == 0
        assert daily_reset.attributes["last_reset"] == "2026-12-11T00:00:00+02:00"
        monthly_state = hass.states.get(MONTHLY_SAVINGS)
        assert monthly_state.state == daily
        assert monthly_state.attributes["covered_hours"] == 0.25
        assert monthly_state.attributes["last_reset"] == "2026-12-01T00:00:00+02:00"

        # Sign settings apply to each source independently of its units.
        now = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)
        hass.states.async_set(new_load, "-2500", {"unit_of_measurement": "W"})
        hass.states.async_set(HEAT_SOURCE, "-3", {"unit_of_measurement": "kW"})
        hass.states.async_set(BATTERY_POWER, "-2000", {"unit_of_measurement": "W"})
        hass.states.async_set(
            "sensor.solar_forecast",
            "0",
            {
                "forecast": [
                    {"datetime": "invalid", "watts": -1000},
                    None,
                    {"datetime": (now + timedelta(hours=1)).isoformat(), "watts": 500},
                ]
            },
        )
        publish_pv(-1000)
        form = await flow.async_init(
            "grid_optimizer",
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        await flow.async_configure(
            form["flow_id"], {**required_inputs, "load": new_load, "invert_load": True}
        )
        await flow.async_configure(
            form["flow_id"],
            group_optional(
                {
                    **{
                        key: entry.data[key]
                        for key in optional_inputs
                        if key in entry.data
                        and key not in {"grid_import_energy", "grid_export_energy"}
                    },
                    **INVERT_OPTIONAL_POWER,
                }
            ),
        )
        result = await flow.async_configure(form["flow_id"], {**limits, "capacity": 12})
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        reader = entry.runtime_data
        assert not reader._load.samples  # Do not train on the old polarity.
        assert reader.savings is None
        assert hass.states.get(PLANNED_IMPORTS).attributes["slot_count"] > 0
        assert hass.states.get(PLANNED_EXPORTS).attributes["slot_count"] > 0
        assert float(hass.states.get(LOAD_FORECAST).state) == 2500
        assert float(hass.states.get(HEAT_FORECAST).state) == 3000
        # Slower optional inputs (like solar_forecast) mark dependent entities unknown
        # on startup and activate immediately when ready without logging warnings.
        hass.states.async_set("sensor.solar_forecast", STATE_UNAVAILABLE)
        caplog.clear()
        assert await hass.config_entries.async_reload(entry.entry_id)
        reader = entry.runtime_data
        for entity in (
            STRATEGY,
            DISPATCH_PLAN,
            PLANNED_IMPORTS,
            PLANNED_EXPORTS,
            TIME_TO_FULL,
        ):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        # Backup solar is disabled in Options, so backup runtime does not need solar.
        assert hass.states.get(BACKUP_RUNTIME).state != STATE_UNKNOWN
        assert "Dispatch unavailable" not in caplog.text
        hass.states.async_set(
            "sensor.solar_forecast",
            "0",
            {
                "forecast": [
                    {"datetime": "invalid", "watts": -1000},
                    None,
                    {"datetime": (now + timedelta(hours=1)).isoformat(), "watts": 500},
                ]
            },
        )
        await hass.async_block_till_done()
        assert hass.states.get(DISPATCH_PLAN).attributes["plan"][1]["pv_kw"] == 0.5
        now += timedelta(minutes=1)
        publish_pv(-1, "kW")
        await hass.async_block_till_done()
        await reader.async_refresh()
        assert current_dispatch(hass)["pv_kw"] > 0
        assert hass.states.get(LOAD_DEVIATION).state == STATE_UNKNOWN

        hass.states.async_set("sensor.battery", "50", {"unit_of_measurement": "%"})
        await reader.async_refresh()
        assert hass.states.get(BATTERY_COST).state == STATE_UNKNOWN
        now += timedelta(minutes=5)
        for entity, value in ((new_load, "-2500"), (BATTERY_POWER, "-2000")):
            hass.states.async_set(
                entity, value, {"unit_of_measurement": "W"}, timestamp=now.timestamp()
            )
        publish_pv(-3500)
        hass.states.async_set("sensor.battery", "51", {"unit_of_measurement": "%"})
        await reader.async_refresh()
        buy = float(hass.states.get(IMPORT_PRICE).state)
        # PV was 1 kW (< 2.5 kW load) across the 5-minute window before jumping to 3.5 kW.
        assert float(hass.states.get(BATTERY_COST).state) == pytest.approx(
            (buy / 0.96 + 0.01) / 0.95
        )
        now += timedelta(minutes=5)
        for entity, value in ((new_load, "-2500"), (BATTERY_POWER, "-2000")):
            hass.states.async_set(
                entity, value, {"unit_of_measurement": "W"}, timestamp=now.timestamp()
            )
        publish_pv(-3500)
        hass.states.async_set("sensor.battery", "52", {"unit_of_measurement": "%"})
        await reader.async_refresh()
        cost = hass.states.get(BATTERY_COST)
        expected_cost = (0.76 * buy / 0.96 + 0.01) / 0.95
        assert float(cost.state) == pytest.approx(expected_cost)
        assert cost.attributes["priced_energy_percent"] == round(200 / 52, 1)
        assert entities.async_get(BATTERY_COST).original_name == "Battery output cost"

        # A 0% SOC startup blip or missing daytime PV / battery power marks dependent
        # entities unknown without wiping persisted battery output cost inventory.
        hass.states.async_set("sensor.battery", "0", {"unit_of_measurement": "%"})
        await reader.async_refresh()
        assert hass.states.get(BATTERY_COST).state == STATE_UNKNOWN
        assert "priced_energy_percent" not in hass.states.get(BATTERY_COST).attributes
        assert hass.states.get(BACKUP_RUNTIME).state == STATE_UNKNOWN
        hass.states.async_set("sensor.battery", "52", {"unit_of_measurement": "%"})
        await hass.async_block_till_done()
        assert float(hass.states.get(BATTERY_COST).state) == pytest.approx(
            expected_cost
        )
        assert hass.states.get(BATTERY_COST).attributes[
            "priced_energy_percent"
        ] == round(200 / 52, 1)

        hass.states.async_set(PV_POWER, STATE_UNAVAILABLE)
        await reader.async_refresh()
        for entity in (STRATEGY, TIME_TO_FULL, BATTERY_COST):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        assert hass.states.get(BACKUP_RUNTIME).state != STATE_UNKNOWN
        publish_pv(-3500)
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).state != STATE_UNKNOWN
        assert float(hass.states.get(BATTERY_COST).state) == pytest.approx(
            expected_cost
        )

        hass.states.async_set(BATTERY_POWER, STATE_UNAVAILABLE)
        await reader.async_refresh()
        for entity in (TIME_TO_FULL, BATTERY_COST):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        assert hass.states.get(STRATEGY).state != STATE_UNKNOWN
        assert hass.states.get(BACKUP_RUNTIME).state != STATE_UNKNOWN
        saved_last_full = reader.full_charge.last_full
        reader.full_charge.last_full = None
        await reader.async_refresh()
        assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
        reader.full_charge.last_full = saved_last_full
        hass.states.async_set(
            BATTERY_POWER,
            "-2000",
            {"unit_of_measurement": "W"},
            timestamp=now.timestamp(),
        )
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).state != STATE_UNKNOWN

        # Sleeping solar inverters at night (unavailable below horizon) still price grid charge,
        # even if the market price refresh fails and falls back to the cached snapshot.
        now = now.replace(hour=20, minute=0)
        hass.states.async_set(PV_POWER, STATE_UNAVAILABLE)
        hass.states.async_set("sensor.battery", "52", {"unit_of_measurement": "%"})
        await reader.async_refresh()
        now += timedelta(minutes=5)
        hass.states.async_set(
            BATTERY_POWER,
            "-2000",
            {"unit_of_measurement": "W"},
            timestamp=now.timestamp(),
        )
        hass.states.async_set("sensor.battery", "53", {"unit_of_measurement": "%"})
        prices_failed = True
        await reader.async_refresh()
        prices_failed = False
        await reader.async_refresh()
        assert hass.states.get(BATTERY_COST).attributes["priced_energy_percent"] == (
            round(300 / 53, 1)
        )

        # Grid-only setups (without pv_power) still create and update Battery output cost.
        reconfigure_no_pv = await flow.async_init(
            "grid_optimizer",
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        await flow.async_configure(
            reconfigure_no_pv["flow_id"],
            {**required_inputs, "load": new_load, "invert_load": True},
        )
        await flow.async_configure(
            reconfigure_no_pv["flow_id"],
            group_optional(
                {
                    "battery_health": BATTERY_HEALTH,
                    "battery_voltage": "sensor.pack_voltage",
                    "max_cell_voltage": "sensor.max_cell_voltage",
                    "battery_power": BATTERY_POWER,
                    "invert_battery_power": True,
                    "heat_power": HEAT_SOURCE,
                    "invert_heat_power": True,
                    "min_cell_voltage": CELL_VOLTAGE,
                    "heating_energy": HEATING_METER,
                }
            ),
        )
        hass.states.async_set(
            "sensor.pack_voltage", "664", {"unit_of_measurement": "V"}
        )
        hass.states.async_set(
            "sensor.max_cell_voltage", "3.34", {"unit_of_measurement": "V"}
        )
        assert (
            await flow.async_configure(
                reconfigure_no_pv["flow_id"], {**limits, "capacity": 12}
            )
        )["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        grid_only = entry.runtime_data
        assert grid_only.battery_cost is not None
        hass.states.async_set("sensor.battery", "20.001", {"unit_of_measurement": "%"})
        now += timedelta(minutes=5)
        hass.states.async_set(
            BATTERY_POWER,
            "-2000",
            {"unit_of_measurement": "W"},
            timestamp=now.timestamp(),
        )
        await grid_only.async_refresh()
        now += timedelta(minutes=5)
        hass.states.async_set(
            BATTERY_POWER,
            "-2000",
            {"unit_of_measurement": "W"},
            timestamp=now.timestamp(),
        )
        hass.states.async_set("sensor.battery", "21.001", {"unit_of_measurement": "%"})
        await grid_only.async_refresh()
        assert hass.states.get(BATTERY_COST).state != STATE_UNKNOWN

        assert "prices" in hass.states.get(PRICES).state_info["unrecorded_attributes"]
        assert (
            "prices"
            not in hass.states.get(IMPORT_PRICE).state_info["unrecorded_attributes"]
        )

        # Corrupt persisted load data logs a warning and starts a clean profile.
        assert await hass.config_entries.async_unload(entry.entry_id)
        await entry_store(hass, entry.entry_id, "load").async_save({"broken": True})
        # A learned top-off also corrects SOC on ordinary plans after a reload.
        last_full = now - timedelta(days=7)
        await entry_store(hass, entry.entry_id, "full_charge").async_save(
            {
                "source": "sensor.battery",
                "last_full": last_full.isoformat(),
                "at_full": False,
                "deadline": None,
                "low_cell_floor": 0,
                "cell_trip_captured": False,
                "top_off_scope": [BATTERY_POWER, True, 12],
                "partial_top_off_kwh": 0,
                "top_off_sessions": [
                    ((now - timedelta(days=14)).isoformat(), 14, 3, 7.2),
                    (last_full.isoformat(), 7, 2, 3.6),
                ],
            }
        )
        hass.states.async_set("sensor.battery", "90", {"unit_of_measurement": "%"})
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await entry.runtime_data.async_refresh()

        unloaded = entry.runtime_data
        plan = hass.states.get(DISPATCH_PLAN).attributes
        assert plan["maintenance_deadline"] is None
        assert plan["terminal_target_soc"] == pytest.approx(2.5 * 99 / 70)
        floor = float(hass.states.get(MINIMUM_SOC).state)
        assert floor == pytest.approx(1.5 * 99 / 70)
        assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == 12
        now += timedelta(minutes=5)
        await unloaded.async_refresh()
        assert float(hass.states.get(MINIMUM_SOC).state) > floor

        # Unreadable battery_health marks kWh-calibrated discharge floor unknown.
        hass.states.async_set(BATTERY_HEALTH, STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        await unloaded.async_refresh()
        assert hass.states.get(MINIMUM_SOC).state == STATE_UNKNOWN
        hass.states.async_set(BATTERY_HEALTH, "100", {"unit_of_measurement": "%"})
        await hass.async_block_till_done()

        # Charging across 98.5%->99.1% publishes whole-percent target 100%, and
        # charging while clamped at 99% updates BatteryCostTracker via stored SOC.
        hass.states.async_set(
            BATTERY_POWER,
            "-3600",
            {"unit_of_measurement": "W"},
            timestamp=now.timestamp(),
        )
        hass.states.async_set(
            "sensor.battery",
            "98.5",
            {"unit_of_measurement": "%"},
            timestamp=now.timestamp(),
        )
        await hass.async_block_till_done()
        unloaded.settings["full_charge_interval_days"] = 1
        unloaded.full_charge._deadline = now
        await unloaded.async_refresh()
        assert hass.states.get(STRATEGY).state == "import"
        assert hass.states.get(STRATEGY).attributes["end_soc"] == 100

        hass.states.async_set(
            "sensor.battery",
            "99",
            {"unit_of_measurement": "%"},
            timestamp=now.timestamp(),
        )
        await hass.async_block_till_done()
        await unloaded.async_refresh()
        before_pct = hass.states.get(BATTERY_COST).attributes["priced_energy_percent"]
        now += timedelta(minutes=5)
        hass.states.async_set(
            BATTERY_POWER,
            "-3600",
            {"unit_of_measurement": "W"},
            timestamp=now.timestamp(),
        )
        await hass.async_block_till_done()
        await unloaded.async_refresh()
        assert (
            hass.states.get(BATTERY_COST).attributes["priced_energy_percent"]
            > before_pct
        )

        assert unloaded._load.latest_kw == 2.5
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert hass.states.get(EXPORT_LOSS).state == STATE_UNAVAILABLE
        with patch.object(
            unloaded, "async_request_refresh", wraps=unloaded.async_request_refresh
        ) as refresh:
            hass.states.async_set(new_load, STATE_UNAVAILABLE)
            await hass.async_block_till_done()
            hass.states.async_set(new_load, "1", {"unit_of_measurement": "kW"})
            await hass.async_block_till_done()
            refresh.assert_not_called()
        assert unloaded._load.latest_kw == 2.5
        for cancel in scheduled_cancellations:
            cancel.assert_called_once_with()
        saved_files = list(
            (tmp_path / ".storage").glob(f"grid_optimizer.*.{entry.entry_id}")
        )
        assert len(saved_files) >= 5
        await hass.config_entries.async_remove(entry.entry_id)
        assert all(not path.exists() for path in saved_files)
        assert not er.async_entries_for_config_entry(entities, entry.entry_id)
        assert not dr.async_entries_for_config_entry(devices, entry.entry_id)
    finally:
        await hass.async_stop(force=True)
