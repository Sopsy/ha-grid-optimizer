"""Configure Grid Optimizer and its inputs through the UI."""

from asyncio import timeout
from collections.abc import Mapping
from typing import Any, Literal, override

import probatio
from aiohttp import ClientError
from homeassistant import data_entry_flow
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import (
    PERCENTAGE,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfIrradiance,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.helpers.field_visibility import ConditionOperator
from homeassistant.util import dt as dt_util

from .const import DEFAULT_LOW_CELL_VOLTAGE, DOMAIN, GRID_METERS
from .coordinator import GridConfigEntry
from .repairs import NordPoolSourceStatus, async_nordpool_source_status

_TITLE = "Grid Optimizer"
_INVERT = selector.BooleanSelector()
_IMPORT_METER, _EXPORT_METER = GRID_METERS


def _sensor(
    *,
    unit: str | list[str] | None = None,
    device_class: SensorDeviceClass | None = None,
) -> selector.EntitySelector:
    flt: selector.EntityWithDeviceFilterSelectorConfig = {"domain": "sensor"}
    if unit is not None:
        flt["unit_of_measurement"] = unit
    if device_class is not None:
        flt["device_class"] = device_class
    return selector.EntitySelector(selector.EntitySelectorConfig(filter=flt))


_PERCENT_SENSOR = _sensor(unit=PERCENTAGE)
_POWER_SENSOR = _sensor(unit=[UnitOfPower.WATT, UnitOfPower.KILO_WATT])
_ENERGY_SENSOR = _sensor(unit=[UnitOfEnergy.WATT_HOUR, UnitOfEnergy.KILO_WATT_HOUR])
_VOLTAGE_SENSOR = _sensor(
    unit=[UnitOfElectricPotential.VOLT, UnitOfElectricPotential.MILLIVOLT]
)
_IRRADIANCE_SENSOR = _sensor(unit=[UnitOfIrradiance.WATTS_PER_SQUARE_METER, "W/m2"])


def _invert_option(field: str) -> data_entry_flow.Optional:
    return data_entry_flow.Optional(
        f"invert_{field}",
        visible={"field": field, "operator": ConditionOperator.EXISTS},
    )


def _required_sources_schema(hass: HomeAssistant) -> probatio.Schema:
    areas = sorted(
        {
            area
            for entry in hass.config_entries.async_entries(
                "nordpool", include_ignore=False, include_disabled=False
            )
            if isinstance(configured := entry.data.get("areas"), (list, tuple))
            for area in configured
            if isinstance(area, str) and area
        }
    )
    return probatio.Schema(
        {
            # The 2026.12 frontend requires an initial value for this selector.
            probatio.Required(
                "nordpool_entry", description={"suggested_value": ""}
            ): selector.ConfigEntrySelector({"integration": "nordpool"}),
            probatio.Required("area"): selector.SelectSelector(
                {
                    "options": areas,
                    "custom_value": True,
                    "mode": selector.SelectSelectorMode.DROPDOWN,
                    "sort": True,
                }
            ),
            probatio.Required("soc"): _PERCENT_SENSOR,
            probatio.Required("load"): _POWER_SENSOR,
            _invert_option("load"): _INVERT,
        }
    )


_OPTIONAL_SECTIONS: dict[str, dict[Any, Any]] = {
    "battery": {
        probatio.Optional("battery_health"): _PERCENT_SENSOR,
        probatio.Optional("min_cell_voltage"): _VOLTAGE_SENSOR,
        probatio.Optional("battery_power"): _POWER_SENSOR,
        _invert_option("battery_power"): _INVERT,
    },
    "grid": {
        probatio.Optional(_IMPORT_METER): _ENERGY_SENSOR,
        probatio.Optional(_EXPORT_METER): _ENERGY_SENSOR,
    },
    "solar": {
        probatio.Optional("pv_forecast"): _sensor(),
        probatio.Optional("pv_power"): _POWER_SENSOR,
        _invert_option("pv_power"): _INVERT,
        probatio.Optional("solar_irradiance"): _IRRADIANCE_SENSOR,
    },
    "heating_and_weather": {
        probatio.Optional("heating_energy"): _ENERGY_SENSOR,
        probatio.Optional("heat_power"): _POWER_SENSOR,
        _invert_option("heat_power"): _INVERT,
        probatio.Optional("outdoor_temperature"): _sensor(
            device_class=SensorDeviceClass.TEMPERATURE
        ),
        probatio.Optional("weather"): selector.EntitySelector(
            {"filter": {"domain": "weather"}}
        ),
        probatio.Optional("workday_calendar"): selector.EntitySelector(
            {"filter": {"domain": "calendar"}}
        ),
    },
}
_OPTIONAL_SECTION_KEYS = {
    name: tuple(str(key.schema) for key in fields)
    for name, fields in _OPTIONAL_SECTIONS.items()
}


def _numeric_field(
    unit: str,
    minimum: float = 0,
    maximum: float | None = None,
    *,
    step: Literal["any"] | float = "any",
) -> selector.NumberSelector:
    """Create a numeric box with units, allowing decimals by default."""
    config: selector.NumberSelectorConfig = {
        "min": minimum,
        "step": step,
        "mode": selector.NumberSelectorMode.BOX,
        "unit_of_measurement": unit,
    }
    if maximum is not None:
        config["max"] = maximum
    return selector.NumberSelector(config)


_POWER = _numeric_field("kW")
_POSITIVE_POWER = _numeric_field("kW", 0.01)
_EFFICIENCY = _numeric_field("%", 1, 100)
_PERCENT = _numeric_field("%", maximum=100)
_PRICE = _numeric_field("EUR/kWh")
_BATTERY = probatio.Schema(
    {
        probatio.Required("capacity"): _numeric_field("kWh", 0.01),
        probatio.Required("inverter_kw"): _POSITIVE_POWER,
        probatio.Required("charge_kw"): _POSITIVE_POWER,
        probatio.Required("absorption_kw"): _POSITIVE_POWER,
        probatio.Required("import_kw"): _POWER,
        probatio.Required("export_kw"): _POWER,
        probatio.Required(
            "low_cell_voltage", default=DEFAULT_LOW_CELL_VOLTAGE
        ): _numeric_field("V", 0.01),
        probatio.Required("charge_efficiency", default=96): _EFFICIENCY,
        probatio.Required("discharge_efficiency", default=95): _EFFICIENCY,
        probatio.Required("wear", default=0.01): _PRICE,
    }
)
_OPTIONS = probatio.Schema(
    {
        probatio.Required("minimum_soc", default=10): _PERCENT,
        probatio.Required("terminal_soc", default=50): _PERCENT,
        probatio.Required("full_charge_interval_days", default=0): _numeric_field(
            UnitOfTime.DAYS, step=1
        ),
        probatio.Optional("backup_minimum_soc"): _PERCENT,
        probatio.Optional("backup_solar", default=True): selector.BooleanSelector(),
        probatio.Required("buy_fee", default=0): _PRICE,
        probatio.Required("tax", default=0): _PRICE,
        probatio.Required("day_transfer", default=0): _PRICE,
        probatio.Required("night_transfer", default=0): _PRICE,
        probatio.Required("vat_percent", default=0): _PERCENT,
        probatio.Required("sell_fee", default=0): _PRICE,
    }
)


class GridOptimizerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Collect input entities, hardware limits, and tariff details."""

    VERSION = 1
    _data: dict[str, Any]

    @staticmethod
    @callback
    @override
    def async_get_options_flow(
        config_entry: GridConfigEntry,
    ) -> GridOptimizerOptionsFlow:
        """Open the battery level and tariff options."""
        return GridOptimizerOptionsFlow()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect required sources for a new entry."""
        return await self._async_required_sources(SOURCE_USER, user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect required sources for an existing entry."""
        return await self._async_required_sources(SOURCE_RECONFIGURE, user_input)

    async def _async_required_sources(
        self, step: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        schema = _required_sources_schema(self.hass)
        if user_input is None:
            return _show_form(self, step, schema, self._saved_data)
        data = {**user_input, "area": user_input["area"].strip().upper()}
        if errors := await self._async_nordpool_errors(data):
            return _show_form(self, step, schema, user_input, errors)
        self._data = data
        return await self.async_step_optional_sources()

    async def _async_nordpool_errors(self, data: dict[str, Any]) -> dict[str, str]:
        status = async_nordpool_source_status(self.hass, data)
        if status is NordPoolSourceStatus.AREA_INVALID:
            return {"area": "invalid_area"}
        if status is not NordPoolSourceStatus.VALID:
            return {"nordpool_entry": "invalid_nordpool"}

        entry_id, area = data["nordpool_entry"], data["area"]
        saved = self._saved_data
        if (entry_id, area) != (saved.get("nordpool_entry"), saved.get("area")) and (
            not await _async_nordpool_available(self.hass, entry_id, area)
        ):
            return {"nordpool_entry": "cannot_connect"}
        return {}

    async def async_step_optional_sources(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect optional sources and validate the grid meter pair."""
        if user_input is None:
            return _show_optional_sources(self, self._saved_data)
        flat = {
            key: value for group in user_input.values() for key, value in group.items()
        }
        cleaned = {
            key: value
            for key, value in flat.items()
            if not key.startswith("invert_") or flat.get(key.removeprefix("invert_"))
        }
        import_meter = cleaned.get(_IMPORT_METER)
        export_meter = cleaned.get(_EXPORT_METER)
        if bool(import_meter) != bool(export_meter):
            return _show_optional_sources(self, cleaned, {"base": "grid_meter_pair"})
        if import_meter and import_meter == export_meter:
            return _show_optional_sources(self, cleaned, {"base": "same_grid_meter"})

        self._data.update(cleaned)
        return await self.async_step_battery()

    @property
    def _saved_data(self) -> Mapping[str, Any]:
        if self.source == SOURCE_RECONFIGURE:
            return self._get_reconfigure_entry().data
        return {}

    async def async_step_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate settings that depend on other numeric fields."""
        reconfigure = self.source == SOURCE_RECONFIGURE
        if user_input is None:
            return _show_form(
                self, "battery", _BATTERY, self._saved_data, last_step=reconfigure
            )
        errors = {}
        if user_input["charge_kw"] > user_input["inverter_kw"]:
            errors["charge_kw"] = "charge_above_inverter"
        if user_input["absorption_kw"] > user_input["charge_kw"]:
            errors["absorption_kw"] = "absorption_above_charge"
        if errors:
            return _show_form(
                self, "battery", _BATTERY, user_input, errors, last_step=reconfigure
            )

        self._data.update(user_input)
        if reconfigure:
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(),
                data=self._data,
                reload_even_if_entry_is_unchanged=False,
            )
        return await self.async_step_settings()

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect battery levels and tariffs during initial setup."""
        normalized, errors = _validate_options(user_input)
        if normalized is not None:
            return self.async_create_entry(
                title=_TITLE, data=self._data, options=normalized
            )
        return _show_form(
            self, "settings", _OPTIONS, user_input, errors, last_step=True
        )


class GridOptimizerOptionsFlow(OptionsFlowWithReload):
    """Change battery levels and tariffs without reconfiguring hardware."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the minimum battery level, reserve, and tariffs."""
        normalized, errors = _validate_options(user_input)
        if normalized is not None:
            return self.async_create_entry(title="", data=normalized)
        values = self.config_entry.options if user_input is None else user_input
        return _show_form(self, "init", _OPTIONS, values, errors, last_step=True)


def _show_optional_sources(
    flow: ConfigFlow,
    values: Mapping[str, Any],
    errors: dict[str, str] | None = None,
) -> ConfigFlowResult:
    grouped = {
        name: {key: values[key] for key in keys if key in values}
        for name, keys in _OPTIONAL_SECTION_KEYS.items()
    }
    schema = probatio.Schema(
        {
            probatio.Optional(name): data_entry_flow.section(
                probatio.Schema(fields),
                {"collapsed": not grouped[name]},
            )
            for name, fields in _OPTIONAL_SECTIONS.items()
        }
    )
    return _show_form(flow, "optional_sources", schema, grouped, errors)


def _show_form(
    flow: ConfigFlow | OptionsFlowWithReload,
    step: str,
    schema: probatio.Schema,
    values: Mapping[str, Any] | None,
    errors: dict[str, str] | None = None,
    *,
    last_step: bool = False,
) -> ConfigFlowResult:
    return flow.async_show_form(
        step_id=step,
        data_schema=flow.add_suggested_values_to_schema(schema, values),
        errors=errors or {},
        last_step=last_step,
    )


async def _async_nordpool_available(
    hass: HomeAssistant, entry_id: str, area: str
) -> bool:
    """Verify that the selected service can supply today's published EUR prices."""
    zone = await dt_util.async_get_time_zone("Europe/Oslo")
    if zone is None:
        return False
    try:
        async with timeout(15):
            response = await hass.services.async_call(
                "nordpool",
                "get_prices_for_date",
                {
                    "config_entry": entry_id,
                    "date": dt_util.utcnow().astimezone(zone).date().isoformat(),
                    "areas": [area],
                    "currency": "EUR",
                },
                blocking=True,
                return_response=True,
            )
    except HomeAssistantError, ClientError, TimeoutError, KeyError:
        return False

    rows = (response or {}).get(area)
    return isinstance(rows, list) and bool(rows)


def _validate_options(
    values: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, str]]:
    if values is None:
        return None, {}
    errors: dict[str, str] = {}
    if values["terminal_soc"] < values["minimum_soc"]:
        errors["terminal_soc"] = "terminal_below_minimum"
    days = values["full_charge_interval_days"]
    if not float(days).is_integer():
        errors["full_charge_interval_days"] = "full_charge_interval_not_whole"
    if errors:
        return None, errors
    return {**values, "full_charge_interval_days": int(days)}, {}
