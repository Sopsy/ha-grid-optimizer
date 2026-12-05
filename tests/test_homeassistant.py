"""Smoke-test the custom integration on Home Assistant 2026.12 Core."""

from asyncio import get_running_loop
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
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.helpers.icon import async_get_icons
from homeassistant.util import dt as dt_util

AREA = "FI"
FIRST = datetime(2026, 12, 7, 6, tzinfo=UTC)
STRATEGY = "sensor.planned_battery_mode"
PRICES = "sensor.price_feed_updated"
TOTAL_PRICE = "sensor.import_price_excl_vat"
EFFECTIVE_CAPACITY = "sensor.effective_battery_capacity"
MINIMUM_SOC = "sensor.minimum_battery_level"
CELL_FLOOR = "sensor.low_cell_discharge_floor"
CELL_VOLTAGE = "sensor.minimum_cell_voltage"
LAST_FULL = "sensor.last_full_battery_charge"
BATTERY_HEALTH = "sensor.battery_health"
LIVE_CHARGE_LIMIT = "sensor.live_charge_limit"
LIVE_DISCHARGE_LIMIT = "sensor.live_discharge_limit"
BATTERY_VOLTAGE = "sensor.battery_voltage"
CHARGE_TARGET = "sensor.level_after_next_grid_charge"
SALE_PRICE = "sensor.lowest_planned_battery_sale_price"
DAILY_SAVINGS = "sensor.expected_daily_savings"
MONTHLY_SAVINGS = "sensor.expected_monthly_savings"
LOAD_SOURCE = "sensor.house_load"
LOAD_FORECAST = "sensor.household_load_forecast"
HEAT_SOURCE = "sensor.fireplace_heat"
HEAT_FORECAST = "sensor.external_heat_forecast"
WEATHER = "weather.local"
OUTDOOR = "sensor.outdoor_temperature"
PV_POWER = "sensor.pv_power"
IRRADIANCE = "sensor.solar_irradiance"
HEATING_METER = "sensor.heating_electricity"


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
    schedule = Mock(wraps=async_track_utc_time_change)
    monkeypatch.setattr(
        "custom_components.grid_optimizer.async_track_utc_time_change", schedule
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
        source_checks = []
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
            if "currency" in call.data:
                assert call.data["currency"] == "EUR"
                prices_called.append(call.data["date"])
            else:
                source_checks.append(call.data["date"])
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
                points = enumerate((40, 20, 300), start=-1)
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
        hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "W"})
        hass.states.async_set(HEAT_SOURCE, "0", {"unit_of_measurement": "W"})
        hass.states.async_set(OUTDOOR, "-4", {"unit_of_measurement": "°C"})
        hass.states.async_set("sensor.solar_forecast", "0")
        publish_pv(0)
        publish_irradiance("0")
        publish_heating("10000")
        inputs = {
            "nordpool_entry": nordpool.entry_id,
            "area": "fi",
            "soc": "sensor.battery",
            "live_charge_limit": LIVE_CHARGE_LIMIT,
            "live_discharge_limit": LIVE_DISCHARGE_LIMIT,
            "battery_voltage": BATTERY_VOLTAGE,
            "min_cell_voltage": CELL_VOLTAGE,
            "load": LOAD_SOURCE,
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
        picker = next(
            field
            for field in view._prepare_result_json(user)["data_schema"]
            if field["name"] == "nordpool_entry"
        )
        assert picker["selector"] == {"config_entry": {"integration": "nordpool"}}
        assert picker["required"] and "default" not in picker
        assert picker.get("description", {}).get("suggested_value") == ""
        health_picker = next(
            field
            for field in view._prepare_result_json(user)["data_schema"]
            if field["name"] == "battery_health"
        )
        assert not health_picker.get("required", False)
        assert health_picker["selector"] == {
            "entity": {"domain": ["sensor"], "multiple": False, "reorder": False}
        }
        weather_picker = next(
            field
            for field in view._prepare_result_json(user)["data_schema"]
            if field["name"] == "weather"
        )
        assert not weather_picker.get("required", False)
        assert weather_picker["selector"]["entity"]["domain"] == ["weather"]
        heating_picker = next(
            field
            for field in view._prepare_result_json(user)["data_schema"]
            if field["name"] == "heating_energy"
        )
        assert not heating_picker.get("required", False)
        outdoor_picker = next(
            field
            for field in view._prepare_result_json(user)["data_schema"]
            if field["name"] == "outdoor_temperature"
        )
        assert not outdoor_picker.get("required", False)
        assert outdoor_picker["selector"]["entity"]["device_class"] == ["temperature"]
        irradiance_picker = next(
            field
            for field in view._prepare_result_json(user)["data_schema"]
            if field["name"] == "solar_irradiance"
        )
        assert not irradiance_picker.get("required", False)
        cell_picker = next(
            field
            for field in view._prepare_result_json(user)["data_schema"]
            if field["name"] == "min_cell_voltage"
        )
        assert not cell_picker.get("required", False)
        heat_picker = next(
            field
            for field in view._prepare_result_json(user)["data_schema"]
            if field["name"] == "heat_power"
        )
        assert not heat_picker.get("required", False)
        flow_id = user["flow_id"]
        invalid_area = await flow.async_configure(flow_id, {**inputs, "area": "NO1"})
        assert invalid_area["errors"] == {"area": "invalid_area"}
        battery_form = await flow.async_configure(flow_id, inputs)
        assert battery_form["step_id"] == "battery"
        assert source_checks == ["2026-12-07"]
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
        fields = {
            field["name"]: field
            for field in view._prepare_result_json(settings_form)["data_schema"]
        }
        assert fields.keys() == {*settings, "buy_fee", "full_charge_interval_days"}
        assert fields["minimum_soc"]["default"] == 10
        assert fields["terminal_soc"]["default"] == 20
        assert fields["full_charge_interval_days"]["default"] == 0
        assert fields["full_charge_interval_days"]["selector"]["number"]["step"] == 1
        invalid_settings = await flow.async_configure(
            flow_id, {**settings, "minimum_soc": 10}
        )
        assert invalid_settings["errors"] == {"terminal_soc": "terminal_below_minimum"}

        def publish_forecasts():
            hass.states.async_set("calendar.workdays", "on")
            hass.states.async_set(
                WEATHER, "cloudy", {"temperature": 3, "temperature_unit": "°C"}
            )
            hass.states.async_set("sensor.solar_forecast", "0", {"forecast": []})
            hass.states.async_set(
                LIVE_CHARGE_LIMIT, "160", {"unit_of_measurement": "A"}
            )
            hass.states.async_set(
                LIVE_DISCHARGE_LIMIT, "0.5", {"unit_of_measurement": "kW"}
            )

        get_running_loop().call_later(0.2, publish_forecasts)
        get_running_loop().call_later(
            0.25,
            hass.states.async_set,
            BATTERY_VOLTAGE,
            "50",
            {"unit_of_measurement": "V"},
        )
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
        }
        assert entry.options.keys().isdisjoint(entry.data)
        assert len(weather_called) == 1

        devices = dr.async_get(hass)
        entities = er.async_get(hass)
        (service,) = dr.async_entries_for_config_entry(devices, entry.entry_id)
        assert service.entry_type == dr.DeviceEntryType.SERVICE
        assert service.name == entry.title
        sensors = er.async_entries_for_config_entry(entities, entry.entry_id)
        assert len(sensors) == 19
        assert {sensor.device_id for sensor in sensors} == {service.id}
        for sensor in sensors:
            assert sensor.entity_id == f"sensor.{sensor.translation_key}"
            assert sensor.unique_id == f"{entry.entry_id}_{sensor.translation_key}"
        diagnostics = {
            sensor.entity_id
            for sensor in sensors
            if sensor.entity_category == EntityCategory.DIAGNOSTIC
        }
        assert {PRICES, LAST_FULL, MINIMUM_SOC} <= diagnostics
        assert {
            sensor.entity_id
            for sensor in sensors
            if sensor.disabled_by == er.RegistryEntryDisabler.INTEGRATION
        } == {
            "sensor.charging_efficiency",
            "sensor.discharging_efficiency",
            "sensor.battery_wear_cost",
        }
        assert entities.async_get(STRATEGY).original_name == "Planned battery mode"
        assert entities.async_get(MINIMUM_SOC).original_name == "Minimum battery level"
        assert (
            entities.async_get(CELL_FLOOR).original_name == "Low-cell discharge floor"
        )
        assert float(hass.states.get(CELL_FLOOR).state) == 0
        assert (
            hass.states.get(CELL_FLOOR).attributes["unit_of_measurement"] == PERCENTAGE
        )
        assert hass.states.get(LAST_FULL).state == STATE_UNKNOWN
        assert (
            entities.async_get(CHARGE_TARGET).original_name
            == "Level after next grid charge"
        )
        icons = await async_get_icons(hass, "entity", {"grid_optimizer"})
        sensor_icons = icons["grid_optimizer"]["sensor"]
        assert set(sensor_icons) == {sensor.translation_key for sensor in sensors}
        assert all(icon["default"].startswith("mdi:") for icon in sensor_icons.values())
        # The MDI tower arrows are named from the grid's perspective.
        assert sensor_icons["planned_battery_mode"]["state"] == {
            "import": "mdi:transmission-tower-export",
            "export": "mdi:transmission-tower-import",
            "forbid": "mdi:home-battery",
            "passthrough": "mdi:solar-power-variant-outline",
        }
        assert (
            sensor_icons["battery_wear_cost"]["default"] == "mdi:battery-minus-outline"
        )

        state = hass.states.get(STRATEGY)
        assert state.state == "import"
        assert (
            state.attributes["friendly_name"] == "Grid Optimizer Planned battery mode"
        )
        assert state.attributes["grid_charge_kw"] == pytest.approx(5)
        assert state.attributes["buy_eur_per_kwh"] == pytest.approx(0.0868)
        assert state.attributes["load_kw"] == 1
        assert state.attributes["pv_kw"] == 0
        for entity in (DAILY_SAVINGS, MONTHLY_SAVINGS):
            assert hass.states.get(entity).state == STATE_UNAVAILABLE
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
        assert (
            state.attributes["valid_until"] == (FIRST + timedelta(hours=1)).isoformat()
        )
        assert state.attributes["plan"][1]["strategy"] == "export"
        assert float(hass.states.get(SALE_PRICE).state) == pytest.approx(0.27)
        assert float(hass.states.get(CHARGE_TARGET).state) == pytest.approx(40)
        assert hass.states.get(PRICES).attributes["prices"] == [
            {"t": "2026-12-07T07:00:00+02:00", "p": 0.09, "r": 0.04},
            {"t": "2026-12-07T08:00:00+02:00", "p": 0.07, "r": 0.02},
            {"t": "2026-12-07T09:00:00+02:00", "p": 0.35, "r": 0.30},
        ]
        for entity, expected in {
            TOTAL_PRICE: 0.07,
            "sensor.rated_battery_capacity": 10,
            EFFECTIVE_CAPACITY: 10,
            "sensor.export_fee": 0.03,
            "sensor.import_taxes": 0.01,
        }.items():
            assert float(hass.states.get(entity).state) == pytest.approx(expected)
        minimum_soc = hass.states.get(MINIMUM_SOC)
        assert float(minimum_soc.state) == 0
        assert minimum_soc.attributes["unit_of_measurement"] == PERCENTAGE
        feed_timestamp = hass.states.get(PRICES).state
        assert datetime.fromisoformat(feed_timestamp) == FIRST + timedelta(minutes=10)
        await entry.runtime_data.async_refresh()
        assert prices_called == ["2026-12-07", "2026-12-08"]
        assert len(calendar_called) == 1
        monkeypatch.setattr(dt_util, "utcnow", lambda: FIRST + timedelta(hours=1))
        await entry.runtime_data.async_refresh()
        assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.35)
        assert hass.states.get(PRICES).state == feed_timestamp
        assert prices_called == ["2026-12-07", "2026-12-08", "2026-12-08"]
        assert len(calendar_called) == 2

        now = FIRST + timedelta(hours=1, minutes=30)
        monkeypatch.setattr(dt_util, "utcnow", lambda: now)
        calendar_failed = True
        caplog.clear()
        for _ in range(2):
            await entry.runtime_data.async_refresh()
            assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.35)
            assert hass.states.get(STRATEGY).state == "passthrough"
        assert caplog.text.count("using Monday to Friday") == 1
        assert len(calendar_called) == 3

        calendar_failed = False
        saved_events, workday_events = workday_events, []
        now += timedelta(minutes=5)
        await entry.runtime_data.async_refresh()
        assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.33)
        assert caplog.text.count("Workday calendar calendar.workdays recovered") == 1

        hass.states.async_set("calendar.workdays", STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.35)
        assert caplog.text.count("using Monday to Friday") == 2
        hass.states.async_set("calendar.workdays", "on")
        workday_events = saved_events
        await entry.runtime_data.async_refresh()

        calls_before_reload = prices_called.copy()
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert prices_called == calls_before_reload
        assert hass.states.get(PRICES).state == feed_timestamp
        assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.35)

        monkeypatch.setattr(dt_util, "utcnow", lambda: FIRST + timedelta(minutes=10))

        original_data = dict(entry.data)
        options = hass.config_entries.options
        options_view = OptionManagerFlowIndexView(options)
        form = await options.async_init(entry.entry_id)
        fields = {
            field["name"]: field["description"]["suggested_value"]
            for field in options_view._prepare_result_json(form)["data_schema"]
        }
        assert fields == {**settings, "buy_fee": 0, "full_charge_interval_days": 0}
        changed_settings = {
            **settings,
            "minimum_soc": 1.5,
            "terminal_soc": 2.5,
            "full_charge_interval_days": 1,
            "tax": 0.02,
            "day_transfer": 0.06,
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
        assert float(hass.states.get(MINIMUM_SOC).state) == 1.5
        assert hass.states.get(STRATEGY).attributes["terminal_target_soc"] == 2.5
        assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.10)
        assert float(hass.states.get("sensor.import_taxes").state) == pytest.approx(
            0.02
        )
        assert float(hass.states.get("sensor.export_fee").state) == pytest.approx(0.04)
        assert hass.states.get(STRATEGY).attributes["buy_eur_per_kwh"] == pytest.approx(
            0.124
        )
        assert float(hass.states.get(SALE_PRICE).state) == pytest.approx(0.26)

        # Frequent, valid telemetry must leave the current dispatch unchanged.
        active_data = entry.runtime_data.data
        for pv, voltage, soc in ((1000, 49.8, 0.1), (2000, 50.1, 0.2), (3000, 49.7, 0)):
            publish_pv(pv)
            hass.states.async_set(
                BATTERY_VOLTAGE, voltage, {"unit_of_measurement": "V"}
            )
            hass.states.async_set("sensor.battery", soc, {"unit_of_measurement": "%"})
            await hass.async_block_till_done()
            assert entry.runtime_data.data is active_data

        hass.states.async_set(BATTERY_VOLTAGE, "12.5", {"unit_of_measurement": "V"})
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert entry.runtime_data.data.forecasts is active_data.forecasts
        assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.10)
        paused_data = entry.runtime_data.data
        hass.states.async_set(BATTERY_VOLTAGE, "50", {"unit_of_measurement": "V"})
        await hass.async_block_till_done()
        assert entry.runtime_data.data is paused_data
        hass.states.async_set(BATTERY_VOLTAGE, "12.5", {"unit_of_measurement": "V"})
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
        plan = hass.states.get(STRATEGY).attributes["plan"]
        assert plan[0]["grid_charge_kw"] == 2
        assert plan[0]["start"] == now.isoformat()
        # For an hourly price, the 2 kW meter average covers only 15 of 45 minutes.
        assert plan[0]["pv_kw"] == pytest.approx(2 / 3, abs=0.0001)
        assert plan[1]["pv_kw"] == 0
        assert plan[1]["battery_discharge_kw"] > 0.5
        now += timedelta(minutes=5)
        await schedule.call_args.args[1](now)
        assert hass.states.get(STRATEGY).attributes["start"] == now.isoformat()
        assert hass.states.get(STRATEGY).attributes["pv_kw"] == 0
        forecast = hass.states.get(LOAD_FORECAST).attributes["forecast"]

        hass.states.async_set(LIVE_CHARGE_LIMIT, "2000", {"unit_of_measurement": "W"})
        hass.states.async_set(BATTERY_VOLTAGE, "0", {"unit_of_measurement": "V"})
        await entry.runtime_data.async_refresh()
        assert hass.states.get(STRATEGY).attributes["grid_charge_kw"] == 2

        for value, unit in ((STATE_UNAVAILABLE, "W"), ("-1", "A"), ("10", "A")):
            hass.states.async_set(
                LIVE_DISCHARGE_LIMIT, value, {"unit_of_measurement": unit}
            )
            await entry.runtime_data.async_refresh()
            assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
            assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.10)
            assert hass.states.get(LOAD_FORECAST).attributes["forecast"] == forecast

        hass.states.async_set(BATTERY_VOLTAGE, "50", {"unit_of_measurement": "V"})
        hass.states.async_set("sensor.battery", "40", {"unit_of_measurement": "%"})
        monkeypatch.setattr(dt_util, "utcnow", lambda: FIRST + timedelta(hours=1))
        await entry.runtime_data.async_refresh()
        assert hass.states.get(STRATEGY).attributes["battery_discharge_kw"] == 0.475
        hass.states.async_set(LIVE_DISCHARGE_LIMIT, "0", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        hass.states.async_set(LIVE_DISCHARGE_LIMIT, "10", {"unit_of_measurement": "A"})
        monkeypatch.setattr(dt_util, "utcnow", lambda: FIRST + timedelta(minutes=10))
        hass.states.async_set("sensor.battery", "0", {"unit_of_measurement": "%"})

        reconfigure = await flow.async_init(
            "grid_optimizer",
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        assert reconfigure["step_id"] == "reconfigure"
        schema = view._prepare_result_json(reconfigure)["data_schema"]
        load_picker = next(field for field in schema if field["name"] == "load")
        assert load_picker["required"]
        assert load_picker["description"]["suggested_value"] == LOAD_SOURCE
        heat_picker = next(field for field in schema if field["name"] == "heat_power")
        assert heat_picker["description"]["suggested_value"] == HEAT_SOURCE
        picker = next(field for field in schema if field["name"] == "nordpool_entry")
        assert picker["description"]["suggested_value"] == nordpool.entry_id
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
        live_inputs = {"live_charge_limit", "live_discharge_limit", "battery_voltage"}
        for key in live_inputs:
            picker = next(field for field in schema if field["name"] == key)
            assert not picker.get("required", False)
            assert picker["description"]["suggested_value"] == inputs[key]
        flow_id = reconfigure["flow_id"]
        hass.states.async_set(BATTERY_HEALTH, "80", {"unit_of_measurement": PERCENTAGE})
        battery_form = await flow.async_configure(
            flow_id,
            {
                **{
                    key: value
                    for key, value in inputs.items()
                    if key not in {"workday_calendar", "weather", *live_inputs}
                },
                "battery_health": BATTERY_HEALTH,
            },
        )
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
        assert live_inputs.isdisjoint(entry.data)
        assert entry.data["load"] == LOAD_SOURCE
        assert entry.options == {**changed_settings, "buy_fee": 0}
        assert float(hass.states.get(MINIMUM_SOC).state) == 1.5
        assert hass.states.get(STRATEGY).attributes["terminal_target_soc"] == 2.5
        assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.10)
        (reloaded_service,) = dr.async_entries_for_config_entry(devices, entry.entry_id)
        assert reloaded_service.id == service.id
        assert reloaded_service.name == entry.title == "Grid Optimizer"
        assert hass.states.get(STRATEGY).attributes["plan"][1]["grid_export_kw"] == 0
        assert float(hass.states.get("sensor.rated_battery_capacity").state) == 12
        assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == pytest.approx(9.6)
        assert float(hass.states.get(CHARGE_TARGET).state) == pytest.approx(
            2.5 + 100 / (0.95 * 9.6)
        )

        hass.states.async_set("sensor.battery", STATE_UNAVAILABLE)
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.10)
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert hass.states.get(PRICES).state == STATE_UNAVAILABLE

        # Recreate the service if its device registry entry is missing on reload.
        for sensor in sensors:
            entities.async_update_entity(sensor.entity_id, device_id=None)
        devices.async_remove_device(service.id)
        hass.states.async_set(BATTERY_HEALTH, "0", {"unit_of_measurement": PERCENTAGE})
        hass.states.async_set(LOAD_SOURCE, "invalid", {"unit_of_measurement": "W"})
        loop = get_running_loop()
        loop.call_later(
            0.05,
            hass.states.async_set,
            BATTERY_HEALTH,
            "80",
            {"unit_of_measurement": PERCENTAGE},
        )
        loop.call_later(
            0.1,
            hass.states.async_set,
            "sensor.battery",
            "0",
            {"unit_of_measurement": "%"},
        )
        loop.call_later(
            0.2,
            hass.states.async_set,
            LOAD_SOURCE,
            "1000",
            {"unit_of_measurement": "W"},
        )
        caplog.clear()
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert hass.states.get(STRATEGY).state == "import"
        assert "Dispatch unavailable" not in caplog.text
        await hass.async_block_till_done()
        (recreated_service,) = dr.async_entries_for_config_entry(
            devices, entry.entry_id
        )
        assert entities.async_get(STRATEGY).device_id == recreated_service.id

        assert await hass.config_entries.async_unload(entry.entry_id)
        hass.states.async_set(BATTERY_HEALTH, "0", {"unit_of_measurement": PERCENTAGE})
        caplog.clear()
        with patch(
            "custom_components.grid_optimizer.coordinator._INPUT_STARTUP_GRACE", 0.01
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
        assert "Dispatch unavailable" in caplog.text
        assert f"{BATTERY_HEALTH}; got '0'" in caplog.text
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert hass.states.get(EFFECTIVE_CAPACITY).state == STATE_UNAVAILABLE
        assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.10)

        hass.states.async_set(
            BATTERY_HEALTH, "60.5", {"unit_of_measurement": PERCENTAGE}
        )
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        now = FIRST + timedelta(minutes=15)
        monkeypatch.setattr(dt_util, "utcnow", lambda: now)
        await schedule.call_args.args[1](now)
        assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == pytest.approx(7.26)
        assert caplog.text.count("Dispatch recovered") == 1

        for invalid, unit in (
            (STATE_UNAVAILABLE, PERCENTAGE),
            ("0", PERCENTAGE),
            ("101", PERCENTAGE),
            ("nan", PERCENTAGE),
            ("80", "kWh"),
        ):
            hass.states.async_set(
                BATTERY_HEALTH, invalid, {"unit_of_measurement": unit}
            )
            await entry.runtime_data.async_refresh()
            assert hass.states.get(EFFECTIVE_CAPACITY).state == STATE_UNAVAILABLE
            assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
            assert float(hass.states.get(TOTAL_PRICE).state) == pytest.approx(0.10)

        hass.states.async_set(
            BATTERY_HEALTH, "100", {"unit_of_measurement": PERCENTAGE}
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
        assert hass.states.get(STRATEGY).attributes["load_kw"] == 2.25
        now = FIRST + timedelta(minutes=45)
        await entry.runtime_data.async_refresh()

        def next_day_load():
            return {
                row["datetime"]: row["watts"]
                for row in hass.states.get(LOAD_FORECAST).attributes["forecast"]
            }

        assert next_day_load()["2026-12-08T08:15:00+02:00"] == 2000
        assert next_day_load()["2026-12-08T08:30:00+02:00"] == 3000
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert await hass.config_entries.async_setup(entry.entry_id)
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
        assert hass.states.get(STRATEGY).state != STATE_UNAVAILABLE
        assert hass.states.get(HEAT_FORECAST).state == STATE_UNAVAILABLE
        hass.states.async_set(HEAT_SOURCE, "6000", {"unit_of_measurement": "W"})

        publish_heating("10.25", "kW")
        await entry.runtime_data.async_refresh()
        assert entry.runtime_data._heating_energy() is None
        assert hass.states.get(STRATEGY).state != STATE_UNAVAILABLE
        assert entry.runtime_data._load.heating
        publish_heating("10.25", "kWh")

        hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "kWh"})
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert next_day_load()["2026-12-08T08:15:00+02:00"] == 2000

        new_load = "sensor.replacement_load"
        hass.states.async_set(new_load, "2.5", {"unit_of_measurement": "kW"})
        reconfigure = await flow.async_init(
            "grid_optimizer",
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        flow_id = reconfigure["flow_id"]
        await flow.async_configure(
            flow_id,
            {
                **{
                    key: value
                    for key, value in inputs.items()
                    if key != "outdoor_temperature"
                },
                "load": new_load,
                "battery_health": BATTERY_HEALTH,
            },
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
        assert hass.states.get(STRATEGY).attributes["load_kw"] == 2.5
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
        assert hass.states.get(STRATEGY).attributes["plan"][1][
            "load_kw"
        ] == pytest.approx(weather_adjusted, abs=0.001)
        publish_heating(STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        assert hass.states.get(STRATEGY).attributes["plan"][1]["load_kw"] == 4
        publish_heating("10.25", "kWh")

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
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert float(hass.states.get(MINIMUM_SOC).state) == 1.5

        # A day after the first valid SOC observation, the planner requests 100%.
        delivery_start = FIRST + timedelta(days=1)
        now = delivery_start + timedelta(minutes=10)
        hass.states.async_set(new_load, "2500", {"unit_of_measurement": "W"})
        await entry.runtime_data.async_refresh()
        plan = hass.states.get(STRATEGY).attributes
        assert plan["maintenance_due"] and plan["terminal_target_soc"] == 100
        assert hass.states.get(LAST_FULL).state == STATE_UNKNOWN

        # A real full charge, even with dispatch unavailable, resets the interval.
        hass.states.async_set(new_load, STATE_UNAVAILABLE)
        hass.states.async_set("sensor.battery", "100", {"unit_of_measurement": "%"})
        await entry.runtime_data.async_refresh()
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert datetime.fromisoformat(hass.states.get(LAST_FULL).state) == now
        full_at = now

        now += timedelta(minutes=5)
        hass.states.async_set(new_load, "2500", {"unit_of_measurement": "W"})
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert datetime.fromisoformat(hass.states.get(LAST_FULL).state) == full_at
        hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
        await entry.runtime_data.async_refresh()
        plan = hass.states.get(STRATEGY).attributes
        assert not plan["maintenance_due"] and plan["terminal_target_soc"] == 2.5

        now = delivery_start + timedelta(hours=1)
        hass.states.async_set("sensor.battery", "24", {"unit_of_measurement": "%"})
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(STRATEGY).attributes["battery_discharge_kw"] > 0

        before_voltage_change = entry.runtime_data.data
        hass.states.async_set(CELL_VOLTAGE, "3.21", {"unit_of_measurement": "V"})
        await hass.async_block_till_done()
        assert entry.runtime_data.data is before_voltage_change

        hass.states.async_set(CELL_VOLTAGE, "2.95", {"unit_of_measurement": "V"})
        await hass.async_block_till_done()
        assert float(hass.states.get(CELL_FLOOR).state) == 24
        assert float(hass.states.get(MINIMUM_SOC).state) == 1.5
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert entry.runtime_data.data.forecasts is before_voltage_change.forecasts
        await entry.runtime_data.async_refresh()
        plan = hass.states.get(STRATEGY).attributes
        assert plan["battery_discharge_kw"] == 0
        assert plan["grid_charge_kw"] == 0
        assert not plan["maintenance_due"] and plan["terminal_target_soc"] == 2.5

        hass.states.async_set(CELL_VOLTAGE, STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
        assert hass.states.get(PRICES).state != STATE_UNAVAILABLE
        assert float(hass.states.get(CELL_FLOOR).state) == 24

        hass.states.async_set(CELL_VOLTAGE, "3.2", {"unit_of_measurement": "V"})
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert float(hass.states.get(CELL_FLOOR).state) == 24
        assert hass.states.get(STRATEGY).attributes["battery_discharge_kw"] == 0

        hass.states.async_set("sensor.battery", "100", {"unit_of_measurement": "%"})
        await hass.async_block_till_done()
        assert float(hass.states.get(CELL_FLOOR).state) == 0
        assert float(hass.states.get(MINIMUM_SOC).state) == 1.5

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
        assert hass.states.get(STRATEGY).attributes["load_kw"] == pytest.approx(
            warm_average, abs=0.001
        )

        hass.states.async_set(HEAT_SOURCE, STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        heat = hass.states.get(HEAT_FORECAST)
        assert heat.state == STATE_UNAVAILABLE
        assert "forecast" not in heat.attributes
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
        assert (
            issues.async_get_issue("grid_optimizer", issue_id).translation_key
            == "nordpool_area_invalid"
        )
        hass.config_entries.async_update_entry(nordpool, data={"areas": [AREA]})
        await entry.runtime_data.async_refresh()
        assert issues.async_get_issue("grid_optimizer", issue_id) is None
        assert hass.states.get(STRATEGY).state != STATE_UNAVAILABLE

        now = delivery_start + timedelta(days=2, minutes=10)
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
        await entry.runtime_data.async_refresh()
        assert entry.runtime_data.last_update_success
        assert hass.states.get(STRATEGY).state != STATE_UNAVAILABLE

        daily = hass.states.get(DAILY_SAVINGS)
        monthly = hass.states.get(MONTHLY_SAVINGS)
        for savings in (daily, monthly):
            assert savings.attributes["device_class"] == "monetary"
            assert savings.attributes["unit_of_measurement"] == "EUR"
            assert "state_class" not in savings.attributes
            assert savings.attributes["forecast_hours"] == pytest.approx(40.33)
        attrs = daily.attributes
        expected = (
            (
                attrs["grid_only_cost"]
                - attrs["planned_grid_cost"]
                - attrs["wear_cost"]
                + attrs["stored_energy_adjustment"]
            )
            * 24
            / attrs["forecast_hours"]
        )
        assert expected > 0
        assert float(daily.state) == pytest.approx(expected, abs=0.01)
        assert float(monthly.state) == pytest.approx(expected * 30, abs=0.03)

        hass.states.async_set(new_load, STATE_UNAVAILABLE)
        await entry.runtime_data.async_refresh()
        for entity in (DAILY_SAVINGS, MONTHLY_SAVINGS):
            assert hass.states.get(entity).state == STATE_UNAVAILABLE

        assert await hass.config_entries.async_unload(entry.entry_id)
        saved_files = list(
            (tmp_path / ".storage").glob(f"grid_optimizer.*.{entry.entry_id}")
        )
        assert len(saved_files) == 3
        await hass.config_entries.async_remove(entry.entry_id)
        assert all(not path.exists() for path in saved_files)
        assert not er.async_entries_for_config_entry(entities, entry.entry_id)
        assert not dr.async_entries_for_config_entry(devices, entry.entry_id)
    finally:
        await hass.async_stop(force=True)
