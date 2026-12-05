"""Read-only dispatch, forecast, price, and configuration sensors."""

from datetime import datetime
from typing import override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntityDescription,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .coordinator import GridConfigEntry, GridCoordinator
from .entity import GridEntity
from .forecast import PricedInterval
from .load import PowerForecast, quarter_start
from .optimizer import Dispatch

PARALLEL_UPDATES = 0

_PRICE_UNIT = "EUR/kWh"
_DAILY_SAVINGS = "expected_daily_savings"
_MONTHLY_SAVINGS = "expected_monthly_savings"
_DISPATCH_SENSORS = (
    SensorEntityDescription(
        key="planned_battery_mode",
        translation_key="planned_battery_mode",
        device_class=SensorDeviceClass.ENUM,
        options=["import", "export", "forbid", "passthrough"],
    ),
    SensorEntityDescription(
        key="level_after_next_grid_charge",
        translation_key="level_after_next_grid_charge",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="lowest_planned_battery_sale_price",
        translation_key="lowest_planned_battery_sale_price",
        native_unit_of_measurement=_PRICE_UNIT,
        suggested_display_precision=4,
    ),
)
_SAVINGS_SENSORS = tuple(
    SensorEntityDescription(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="EUR",
        suggested_display_precision=2,
    )
    for key in (_DAILY_SAVINGS, _MONTHLY_SAVINGS)
)
_PRICE_SENSORS = (
    SensorEntityDescription(
        key="price_feed_updated",
        translation_key="price_feed_updated",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="import_price_excl_vat",
        translation_key="import_price_excl_vat",
        native_unit_of_measurement=_PRICE_UNIT,
        suggested_display_precision=5,
    ),
)
_EFFECTIVE_CAPACITY = SensorEntityDescription(
    key="effective_battery_capacity",
    translation_key="effective_battery_capacity",
    device_class=SensorDeviceClass.ENERGY_STORAGE,
    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    suggested_display_precision=2,
)
_LOAD_FORECAST = SensorEntityDescription(
    key="household_load_forecast",
    translation_key="household_load_forecast",
    device_class=SensorDeviceClass.POWER,
    native_unit_of_measurement=UnitOfPower.WATT,
    suggested_display_precision=0,
)
_HEAT_FORECAST = SensorEntityDescription(
    key="external_heat_forecast",
    translation_key="external_heat_forecast",
    device_class=SensorDeviceClass.POWER,
    native_unit_of_measurement=UnitOfPower.WATT,
    suggested_display_precision=0,
)
_BATTERY_OBSERVATIONS = (
    SensorEntityDescription(
        key="last_full_battery_charge",
        translation_key="last_full_battery_charge",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="low_cell_discharge_floor",
        translation_key="low_cell_discharge_floor",
        native_unit_of_measurement=PERCENTAGE,
    ),
)
_SETTINGS = {
    "rated_battery_capacity": ("capacity", UnitOfEnergy.KILO_WATT_HOUR),
    "minimum_battery_level": ("minimum_soc", PERCENTAGE),
    "charging_efficiency": ("charge_efficiency", PERCENTAGE),
    "discharging_efficiency": ("discharge_efficiency", PERCENTAGE),
    "battery_wear_cost": ("wear", _PRICE_UNIT),
    "import_taxes": ("tax", _PRICE_UNIT),
    "export_fee": ("sell_fee", _PRICE_UNIT),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GridConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the entities for a configured optimizer."""
    forecasts = [_LOAD_FORECAST]
    if entry.runtime_data.heat_entity_id:
        forecasts.append(_HEAT_FORECAST)
    async_add_entities(
        [
            *(GridSensor(entry, description) for description in _DISPATCH_SENSORS),
            *(
                GridSavingsSensor(entry, description)
                for description in _SAVINGS_SENSORS
            ),
            *(GridPriceSensor(entry, description) for description in _PRICE_SENSORS),
            *(GridForecastSensor(entry, description) for description in forecasts),
            GridCapacitySensor(entry, _EFFECTIVE_CAPACITY),
            *(
                GridBatteryObservationSensor(entry, description)
                for description in _BATTERY_OBSERVATIONS
            ),
            *(GridSettingSensor(entry, key) for key in _SETTINGS),
        ]
    )


def _dispatch_attributes(step: Dispatch) -> dict[str, str | float]:
    return {
        "start": step.slot.start.isoformat(),
        "end": step.slot.end.isoformat(),
        "strategy": step.strategy,
        "buy_eur_per_kwh": round(step.slot.buy, 6),
        "sell_eur_per_kwh": round(step.slot.sell, 6),
        "load_kw": round(step.slot.load_kw, 4),
        "pv_kw": round(step.slot.pv_kw, 4),
        "grid_import_kw": round(step.grid_import_kw, 4),
        "grid_export_kw": round(step.grid_export_kw, 4),
        "battery_charge_kw": round(step.charge_kw, 4),
        "grid_charge_kw": round(step.grid_charge_kw, 4),
        "battery_discharge_kw": round(step.discharge_kw, 4),
        "battery_export_kw": round(step.battery_export_kw, 4),
        "curtailed_pv_kw": round(step.curtailed_pv_kw, 4),
        "end_soc": round(step.end_soc, 3),
    }


class GridCoordinatorSensor(CoordinatorEntity[GridCoordinator], GridEntity):
    """Identify coordinator-backed sensors by config entry and description."""

    def __init__(
        self, entry: GridConfigEntry, description: SensorEntityDescription
    ) -> None:
        """Set the default entity ID and stable registry identity."""
        super().__init__(entry.runtime_data)
        self.entity_description = description
        self._set_identity(entry, description.key)


class GridSensor(GridCoordinatorSensor):
    """Expose one part of the calculated dispatch plan."""

    _unrecorded_attributes = frozenset({"plan"})

    @property
    @override
    def available(self) -> bool:
        """Never advertise a dispatch that has passed the end of its slot."""
        return (
            super().available
            and (plan := self.coordinator.data.plan) is not None
            and dt_util.utcnow() < plan.steps[0].slot.end
        )

    @property
    @override
    def native_value(self) -> str | float | None:
        """Return the strategy or its associated numeric measurement."""
        plan = self.coordinator.data.plan
        if plan is None:
            return None
        if self.entity_description.key == "planned_battery_mode":
            return plan.steps[0].strategy
        if self.entity_description.key == "level_after_next_grid_charge":
            return plan.next_grid_charge_soc
        return plan.sell_point

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Publish time-bounded dispatch targets and the rolling schedule."""
        if (
            self.entity_description.key != "planned_battery_mode"
            or not self.available
            or (plan := self.coordinator.data.plan) is None
        ):
            return None
        return {
            **_dispatch_attributes(plan.steps[0]),
            "valid_until": plan.steps[0].slot.end.isoformat(),
            "horizon_end": plan.steps[-1].slot.end.isoformat(),
            "maintenance_due": plan.maintenance_due,
            "terminal_target_soc": plan.terminal_target_soc,
            "planned_terminal_soc": round(plan.steps[-1].end_soc, 3),
            "plan": [_dispatch_attributes(step) for step in plan.steps],
        }


class GridSavingsSensor(GridSensor):
    """Expose a rate estimate, not an accumulating monetary total."""

    @property
    @override
    def available(self) -> bool:
        return super().available and self.coordinator.data.savings is not None

    @property
    @override
    def native_value(self) -> float | None:
        if (savings := self.coordinator.data.savings) is None:
            return None
        days = 30 if self.entity_description.key == _MONTHLY_SAVINGS else 1
        return round(savings.daily * days, 2)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        if not self.available or (savings := self.coordinator.data.savings) is None:
            return None
        return {
            "forecast_hours": round(savings.hours, 2),
            "grid_only_cost": round(savings.grid_only_cost, 4),
            "planned_grid_cost": round(savings.planned_grid_cost, 4),
            "wear_cost": round(savings.wear_cost, 4),
            "stored_energy_adjustment": round(savings.stored_energy_adjustment, 4),
        }


class GridForecastSensor(GridCoordinatorSensor):
    """Expose a quarter-hour power profile and its current value."""

    _unrecorded_attributes = frozenset({"forecast"})

    @property
    def _forecast(self) -> PowerForecast:
        forecasts = self.coordinator.data.forecasts
        return (
            forecasts.heat
            if self.entity_description.key == _HEAT_FORECAST.key
            else forecasts.load
        )

    @property
    @override
    def available(self) -> bool:
        return super().available and self.native_value is not None

    @property
    @override
    def native_value(self) -> float | None:
        kw = self._forecast.get(quarter_start(dt_util.utcnow()))
        return round(kw * 1000, 1) if kw is not None else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        if not self.available:
            return None
        zone = dt_util.get_default_time_zone()
        return {
            "forecast": [
                {
                    "datetime": start.astimezone(zone).isoformat(),
                    "watts": round(kw * 1000, 1),
                }
                for start, kw in self._forecast.items()
            ]
        }


class GridPriceSensor(GridCoordinatorSensor):
    """Expose the current pre-VAT buy price and the day-ahead price feed."""

    _unrecorded_attributes = frozenset({"prices"})

    def _current_price(self) -> PricedInterval | None:
        return self.coordinator.data.current_price(dt_util.utcnow())

    @property
    @override
    def available(self) -> bool:
        return super().available and (
            self.entity_description.key == "price_feed_updated"
            or self._current_price() is not None
        )

    @property
    @override
    def native_value(self) -> datetime | float | None:
        if self.entity_description.key == "price_feed_updated":
            return self.coordinator.data.prices_updated_at
        price = self._current_price()
        return price.before_vat if price else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        if self.entity_description.key != "price_feed_updated" or not self.available:
            return None
        zone = dt_util.get_default_time_zone()
        return {
            "prices": [
                {
                    "t": price.start.astimezone(zone).isoformat(),
                    "p": round(price.before_vat, 5),
                    "r": round(price.spot, 5),
                }
                for price in self.coordinator.data.prices
            ]
        }


class GridCapacitySensor(GridCoordinatorSensor):
    """Expose the battery capacity used by the solver."""

    @property
    @override
    def available(self) -> bool:
        return super().available and self.native_value is not None

    @property
    @override
    def native_value(self) -> float | None:
        return self.coordinator.data.effective_capacity


class GridBatteryObservationSensor(GridEntity):
    """Expose measured battery events even if dispatch is unavailable."""

    def __init__(
        self, entry: GridConfigEntry, description: SensorEntityDescription
    ) -> None:
        self._tracker = entry.runtime_data.full_charge
        self.entity_description = description
        self._set_identity(entry, description.key)

    @override
    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self._tracker.signal, self.async_write_ha_state
            )
        )

    @property
    @override
    def native_value(self) -> datetime | float | None:
        if self.entity_description.key == "last_full_battery_charge":
            return self._tracker.last_full
        return self._tracker.low_cell_floor


class GridSettingSensor(GridEntity):
    """Expose a configured value independently of forecast and dispatch updates."""

    def __init__(self, entry: GridConfigEntry, key: str) -> None:
        """Publish the configured value without creating a second setting."""
        setting, unit = _SETTINGS[key]
        self.entity_description = SensorEntityDescription(
            key=key,
            translation_key=key,
            native_unit_of_measurement=unit,
            suggested_display_precision=5 if unit == _PRICE_UNIT else None,
            device_class=(
                SensorDeviceClass.ENERGY_STORAGE
                if key == "rated_battery_capacity"
                else None
            ),
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=key
            not in {
                "charging_efficiency",
                "discharging_efficiency",
                "battery_wear_cost",
            },
        )
        self._set_identity(entry, key)
        self._attr_native_value = entry.runtime_data.settings[setting]
