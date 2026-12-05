"""Configure Grid Optimizer and its inputs through the UI."""

from asyncio import timeout
from collections.abc import Mapping
from math import isfinite
from typing import Any, override

import probatio
from aiohttp import ClientError
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from .const import DEFAULT_LOW_CELL_VOLTAGE, DOMAIN
from .coordinator import GridConfigEntry

_TITLE = "Grid Optimizer"
_SOURCES = probatio.Schema(
    {
        # The 2026.12 frontend requires an initial value for this selector.
        probatio.Required(
            "nordpool_entry", description={"suggested_value": ""}
        ): selector.ConfigEntrySelector({"integration": "nordpool"}),
        probatio.Required("area"): selector.TextSelector(),
        probatio.Required("soc"): selector.EntitySelector({"domain": "sensor"}),
        probatio.Optional("battery_health"): selector.EntitySelector(
            {"domain": "sensor"}
        ),
        probatio.Optional("live_charge_limit"): selector.EntitySelector(
            {"domain": "sensor"}
        ),
        probatio.Optional("live_discharge_limit"): selector.EntitySelector(
            {"domain": "sensor"}
        ),
        probatio.Optional("battery_voltage"): selector.EntitySelector(
            {"domain": "sensor"}
        ),
        probatio.Optional("min_cell_voltage"): selector.EntitySelector(
            {"domain": "sensor"}
        ),
        probatio.Required("load"): selector.EntitySelector({"domain": "sensor"}),
        probatio.Optional("heating_energy"): selector.EntitySelector(
            {"domain": "sensor"}
        ),
        probatio.Optional("heat_power"): selector.EntitySelector({"domain": "sensor"}),
        probatio.Optional("outdoor_temperature"): selector.EntitySelector(
            {"domain": "sensor", "device_class": SensorDeviceClass.TEMPERATURE}
        ),
        probatio.Optional("weather"): selector.EntitySelector({"domain": "weather"}),
        probatio.Optional("solar_irradiance"): selector.EntitySelector(
            {"domain": "sensor"}
        ),
        probatio.Optional("pv_forecast"): selector.EntitySelector({"domain": "sensor"}),
        probatio.Optional("pv_power"): selector.EntitySelector({"domain": "sensor"}),
        probatio.Optional("workday_calendar"): selector.EntitySelector(
            {"domain": "calendar"}
        ),
    }
)


def _numeric_field(
    unit: str, minimum: float = 0, maximum: float | None = None
) -> selector.NumberSelector:
    """Create a numeric field with units and without rounding decimal input."""
    config: selector.NumberSelectorConfig = {
        "min": minimum,
        "step": "any",
        "mode": selector.NumberSelectorMode.BOX,
        "unit_of_measurement": unit,
    }
    if maximum is not None:
        config["max"] = maximum
    return selector.NumberSelector(config)


_POWER = _numeric_field("kW")
_BATTERY = probatio.Schema(
    {
        probatio.Required("capacity"): _numeric_field("kWh", 0.01),
        probatio.Required("inverter_kw"): _numeric_field("kW", 0.01),
        probatio.Required("charge_kw"): _POWER,
        probatio.Required("absorption_kw"): _POWER,
        probatio.Required("import_kw"): _POWER,
        probatio.Required("export_kw"): _POWER,
        probatio.Required(
            "low_cell_voltage", default=DEFAULT_LOW_CELL_VOLTAGE
        ): _numeric_field("V", 0.01),
        probatio.Required("charge_efficiency", default=96): _numeric_field("%", 1, 100),
        probatio.Required("discharge_efficiency", default=95): _numeric_field(
            "%", 1, 100
        ),
        probatio.Required("wear", default=0.01): _numeric_field("EUR/kWh"),
    }
)
_OPTIONS = probatio.Schema(
    {
        probatio.Required("minimum_soc", default=10): _numeric_field("%", 0, 100),
        probatio.Required("terminal_soc", default=20): _numeric_field("%", 0, 100),
        probatio.Required(
            "full_charge_interval_days", default=0
        ): selector.NumberSelector(
            {
                "min": 0,
                "step": 1,
                "mode": selector.NumberSelectorMode.BOX,
                "unit_of_measurement": UnitOfTime.DAYS,
            }
        ),
        probatio.Required("buy_fee", default=0): _numeric_field("EUR/kWh"),
        probatio.Required("tax", default=0): _numeric_field("EUR/kWh"),
        probatio.Required("day_transfer", default=0): _numeric_field("EUR/kWh"),
        probatio.Required("night_transfer", default=0): _numeric_field("EUR/kWh"),
        probatio.Required("vat_percent", default=0): _numeric_field("%", 0, 100),
        probatio.Required("sell_fee", default=0): _numeric_field("EUR/kWh"),
    }
)


class GridOptimizerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Collect input entities, hardware limits, and tariff details."""

    def __init__(self) -> None:
        """Keep settings until all steps are completed."""
        self._settings: dict[str, Any] = {}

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
        """Collect source settings for a new entry."""
        return await self._async_sources("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect source settings for an existing entry."""
        return await self._async_sources(SOURCE_RECONFIGURE, user_input)

    async def _async_sources(
        self, step: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            source = self.hass.config_entries.async_get_entry(
                user_input["nordpool_entry"]
            )
            area: str = user_input["area"].strip().upper()
            if (
                source is None
                or source.domain != "nordpool"
                or source.disabled_by is not None
            ):
                errors["nordpool_entry"] = "invalid_nordpool"
            elif area not in source.data.get("areas", ()):
                errors["area"] = "invalid_area"
            elif self._market_source_changed(
                source.entry_id, area
            ) and not await _async_nordpool_available(self.hass, source.entry_id, area):
                errors["nordpool_entry"] = "cannot_connect"
            else:
                self._settings.update(user_input, area=area)
                return await self.async_step_battery()
        return self._form(step, _SOURCES, user_input, errors)

    def _market_source_changed(self, entry_id: str, area: str) -> bool:
        """Don't require fresh market data for edits that keep the current source."""
        if self.source != SOURCE_RECONFIGURE:
            return True
        data = self._get_reconfigure_entry().data
        return (entry_id, area) != (data.get("nordpool_entry"), data.get("area"))

    async def async_step_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate settings that depend on other numeric fields."""
        errors = _finite_errors(user_input)
        if user_input is not None:
            if user_input["charge_kw"] > user_input["inverter_kw"]:
                errors["charge_kw"] = "charge_above_inverter"
            if user_input["absorption_kw"] > user_input["charge_kw"]:
                errors["absorption_kw"] = "absorption_above_charge"
            if not errors:
                self._settings.update(user_input)
                if self.source == SOURCE_RECONFIGURE:
                    return self.async_update_reload_and_abort(
                        self._get_reconfigure_entry(),
                        title=_TITLE,
                        data=self._settings,
                    )
                return await self.async_step_settings()
        return self._form("battery", _BATTERY, user_input, errors)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect battery levels and tariffs during initial setup."""
        errors = _options_errors(user_input)
        if user_input is not None and not errors:
            return self.async_create_entry(
                title=_TITLE,
                data=self._settings,
                options=user_input,
            )
        return self._form("settings", _OPTIONS, user_input, errors)

    def _form(
        self,
        step: str,
        schema: probatio.Schema,
        values: Mapping[str, Any] | None,
        errors: dict[str, str],
    ) -> ConfigFlowResult:
        if values is None and self.source == SOURCE_RECONFIGURE:
            values = self._get_reconfigure_entry().data
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(schema, values),
            errors=errors,
        )


class GridOptimizerOptionsFlow(OptionsFlowWithReload):
    """Change battery levels and tariffs without reconfiguring hardware."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the minimum battery level, reserve, and tariffs."""
        errors = _options_errors(user_input)
        if user_input is not None and not errors:
            return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                _OPTIONS,
                self.config_entry.options if user_input is None else user_input,
            ),
            errors=errors,
        )


async def _async_nordpool_available(
    hass: HomeAssistant, entry_id: str, area: str
) -> bool:
    """Verify that the selected service can supply today's published prices."""
    zone = await dt_util.async_get_time_zone("Europe/Oslo")
    if zone is None:
        return False
    try:
        # Use the entry's currency so Nord Pool can serve this from its coordinator cache.
        async with timeout(15):
            response = await hass.services.async_call(
                "nordpool",
                "get_prices_for_date",
                {
                    "config_entry": entry_id,
                    "date": dt_util.utcnow().astimezone(zone).date().isoformat(),
                    "areas": [area],
                },
                blocking=True,
                return_response=True,
            )
    except HomeAssistantError, ClientError, TimeoutError, KeyError:
        return False

    rows = response.get(area) if response is not None else None
    return isinstance(rows, list) and bool(rows)


def _options_errors(values: dict[str, Any] | None) -> dict[str, str]:
    errors = _finite_errors(values)
    if values is not None and not errors:
        if values["terminal_soc"] < values["minimum_soc"]:
            errors["terminal_soc"] = "terminal_below_minimum"
        days = values["full_charge_interval_days"]
        if int(days) != days:
            errors["full_charge_interval_days"] = "full_charge_interval_not_whole"
    return errors


def _finite_errors(values: dict[str, Any] | None) -> dict[str, str]:
    return {
        key: "not_finite"
        for key, value in (values or {}).items()
        if not isfinite(value)
    }
