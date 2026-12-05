"""Read-only dispatch, forecast, price, and battery sensors."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from math import ceil
from typing import Literal, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.signal_type import SignalType

from .coordinator import GridConfigEntry, GridCoordinator, GridData
from .entity import GridCoordinatorEntity, GridEntity
from .load import QUARTER, PowerForecast, quarter_start
from .market import MarketSnapshot
from .optimizer import Dispatch, PlannedFlow, planned_flow
from .savings import Savings, SavingsTracker

PARALLEL_UPDATES = 0

_PRICE_UNIT = "EUR/kWh"


@dataclass(frozen=True, kw_only=True)
class GridSensorDescription[DataT](SensorEntityDescription):
    """Describe a coordinator-backed sensor."""

    value_fn: Callable[[DataT], str | float | datetime | None]
    attr_fn: Callable[[DataT], dict[str, object] | None] | None = None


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


def _eur(value: float) -> float:
    return round(value, 2) + 0.0


def _savings_attributes(savings: Savings) -> dict[str, object] | None:
    if not savings.ready:
        return None
    return {
        "covered_hours": round(savings.covered_hours, 4),
        "grid_only_cost": round(savings.grid_only_cost, 4),
        "import_cost": round(savings.import_cost, 4),
        "export_revenue": round(savings.export_revenue, 4),
    }


def _mode_attributes(data: GridData) -> dict[str, object] | None:
    if (plan := data.plan) is None:
        return None
    step = plan.steps[0]
    if step.strategy == "import":
        target = (
            100
            if step.end_soc > 99
            else max(min(100, int(plan.initial_soc) + 1), round(step.end_soc))
        )
        return {"end_soc": target}
    if step.strategy in ("forbid", "export"):
        return {"discharge_floor": ceil(plan.minimum_soc)}
    return None


def _plan_attributes(data: GridData) -> dict[str, object] | None:
    if (plan := data.plan) is None:
        return None
    return {
        "maintenance_deadline": (
            plan.maintenance_deadline.isoformat() if plan.maintenance_deadline else None
        ),
        "maintenance_top_off_minutes": (
            round(plan.top_off_hours * 60) if plan.top_off_hours is not None else None
        ),
        "early_full_charge": plan.early_full_charge,
        "terminal_target_soc": plan.terminal_target_soc,
        "plan": [_dispatch_attributes(step) for step in plan.steps],
    }


def _watts(kw: float) -> float:
    return round(kw * 1000, 1) + 0.0


def _forecast_value(forecast: PowerForecast) -> float | None:
    kw = forecast.get(quarter_start(dt_util.utcnow()))
    return _watts(kw) if kw is not None else None


def _forecast_attributes(forecast: PowerForecast) -> dict[str, object] | None:
    if not forecast:
        return None
    zone = dt_util.get_default_time_zone()
    return {
        "forecast": [
            {
                "datetime": start.astimezone(zone).isoformat(),
                "watts": _watts(kw),
            }
            for start, kw in forecast.items()
        ]
    }


def _load_deviation_attributes(data: GridData) -> dict[str, object] | None:
    if (deviation := data.forecasts.deviation) is None:
        return None
    zone = dt_util.get_default_time_zone()
    return {
        "measured_load_w": _watts(deviation.measured_kw),
        "forecast_load_w": _watts(deviation.forecast_kw),
        "window_start": deviation.start.astimezone(zone).isoformat(),
        "window_end": (deviation.start + QUARTER).astimezone(zone).isoformat(),
    }


def _forecast_description(
    key: str, select: Callable[[GridData], PowerForecast]
) -> GridSensorDescription[GridData]:
    return GridSensorDescription(
        key=key,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: _forecast_value(select(d)),
        attr_fn=lambda d: _forecast_attributes(select(d)),
    )


def _flow_attributes(flow: PlannedFlow) -> dict[str, object]:
    zone = dt_util.get_default_time_zone()
    return {
        "slot_count": flow.slot_count,
        "slots": [
            {
                "start": start.astimezone(zone).isoformat(),
                "end": end.astimezone(zone).isoformat(),
            }
            for start, end in flow.spans
        ],
    }


def _planned_flow_description(
    key: str, strategy: Literal["import", "export"]
) -> GridSensorDescription[GridData]:
    return GridSensorDescription(
        key=key,
        native_unit_of_measurement="EUR",
        suggested_display_precision=2,
        device_class=SensorDeviceClass.MONETARY,
        value_fn=lambda d: (
            _eur(planned_flow(d.plan, strategy).total_eur)
            if d.plan is not None
            else None
        ),
        attr_fn=lambda d: (
            _flow_attributes(planned_flow(d.plan, strategy))
            if d.plan is not None
            else None
        ),
    )


_BASE_COORDINATOR_SENSORS: tuple[GridSensorDescription[GridData], ...] = (
    GridSensorDescription(
        key="planned_battery_mode",
        device_class=SensorDeviceClass.ENUM,
        options=["import", "export", "forbid", "passthrough"],
        value_fn=lambda d: d.plan.steps[0].strategy if d.plan else None,
        attr_fn=_mode_attributes,
    ),
    GridSensorDescription(
        key="battery_dispatch_plan",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.plan.steps[0].slot.start if d.plan else None,
        attr_fn=_plan_attributes,
    ),
    _planned_flow_description("planned_imports", "import"),
    _planned_flow_description("planned_exports", "export"),
    _forecast_description("household_load_forecast", lambda d: d.forecasts.load),
    GridSensorDescription(
        key="load_forecast_deviation",
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (
            _watts(deviation.measured_kw - deviation.forecast_kw)
            if (deviation := d.forecasts.deviation) is not None
            else None
        ),
        attr_fn=_load_deviation_attributes,
    ),
    GridSensorDescription(
        key="effective_battery_capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.effective_capacity,
        attr_fn=lambda d: {"rated_capacity_kwh": d.rated_capacity},
    ),
    GridSensorDescription(
        key="battery_backup_runtime",
        native_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.battery_estimates.runtime,
    ),
    GridSensorDescription(
        key="battery_time_to_full",
        native_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.battery_estimates.time_to_full,
    ),
)

_HEAT_FORECAST_DESCRIPTION = _forecast_description(
    "external_heat_forecast", lambda d: d.forecasts.heat
)

_BATTERY_OUTPUT_COST = GridSensorDescription[GridData](
    key="battery_output_cost",
    native_unit_of_measurement=_PRICE_UNIT,
    suggested_display_precision=3,
    state_class=SensorStateClass.MEASUREMENT,
    value_fn=lambda d: d.battery_cost.value,
    attr_fn=lambda d: (
        {"priced_energy_percent": round(f * 100, 1)}
        if (f := d.battery_cost.priced_fraction) is not None
        else None
    ),
)

_PRICE_FEED_DESCRIPTION = GridSensorDescription[MarketSnapshot](
    key="price_feed_updated",
    device_class=SensorDeviceClass.TIMESTAMP,
    entity_category=EntityCategory.DIAGNOSTIC,
    value_fn=lambda s: s.updated_at if s.tariff_ready else None,
    attr_fn=lambda s: {"prices": s.price_rows} if s.tariff_ready else None,
)

_LIVE_PRICE_SENSORS: tuple[GridSensorDescription[MarketSnapshot], ...] = (
    GridSensorDescription(
        key="import_price",
        native_unit_of_measurement=_PRICE_UNIT,
        suggested_display_precision=3,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: (
            s.current_price.buy if s.tariff_ready and s.current_price else None
        ),
        attr_fn=lambda s: (
            {"before_vat": s.current_price.before_vat}
            if s.tariff_ready and s.current_price
            else None
        ),
    ),
    GridSensorDescription(
        key="export_compensation",
        native_unit_of_measurement=_PRICE_UNIT,
        suggested_display_precision=3,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s.current_price.sell if s.current_price else None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GridConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the entities for a configured optimizer."""
    coordinator = entry.runtime_data
    descriptions = list(_BASE_COORDINATOR_SENSORS)
    if coordinator.settings.get("heat_power"):
        descriptions.append(_HEAT_FORECAST_DESCRIPTION)
    if coordinator.battery_cost is not None:
        descriptions.append(_BATTERY_OUTPUT_COST)

    signal_sensors: list[SensorEntity] = [
        GridSignalSensor(
            entry,
            SensorEntityDescription(
                key="last_full_battery_charge",
                device_class=SensorDeviceClass.TIMESTAMP,
                entity_category=EntityCategory.DIAGNOSTIC,
            ),
            coordinator.full_charge.signal,
            lambda: coordinator.full_charge.last_full,
        ),
        GridSignalSensor(
            entry,
            SensorEntityDescription(
                key="battery_discharge_floor",
                native_unit_of_measurement=PERCENTAGE,
                suggested_display_precision=1,
                state_class=SensorStateClass.MEASUREMENT,
                entity_category=EntityCategory.DIAGNOSTIC,
            ),
            coordinator.full_charge.signal,
            lambda: coordinator.effective_minimum_soc,
            lambda: (
                {
                    "configured_minimum_soc": coordinator.settings["minimum_soc"],
                    "low_cell_discharge_floor": coordinator.full_charge.reported_empty,
                }
                if coordinator.full_charge.floor_ready
                else None
            ),
            update_coordinator=coordinator,
        ),
    ]
    if tracker := coordinator.savings:
        signal_sensors.extend(
            (
                _savings_sensor(entry, "daily_savings", tracker, lambda: tracker.daily),
                _savings_sensor(
                    entry, "monthly_savings", tracker, lambda: tracker.monthly
                ),
            )
        )

    market = coordinator.market_data
    async_add_entities(
        [
            *(GridSensor(entry, coordinator, desc) for desc in descriptions),
            GridPriceFeedSensor(entry, market, _PRICE_FEED_DESCRIPTION),
            *(GridSensor(entry, market, desc) for desc in _LIVE_PRICE_SENSORS),
            *signal_sensors,
        ]
    )


def _savings_sensor(
    entry: GridConfigEntry,
    key: str,
    tracker: SavingsTracker,
    select: Callable[[], Savings],
) -> GridSignalSensor:
    return GridSignalSensor(
        entry,
        SensorEntityDescription(
            key=key,
            native_unit_of_measurement="EUR",
            suggested_display_precision=2,
            device_class=SensorDeviceClass.MONETARY,
            state_class=SensorStateClass.TOTAL,
        ),
        tracker.signal,
        lambda: _eur(total) if (total := select().total) is not None else None,
        lambda: _savings_attributes(select()),
        lambda: s.period_start if (s := select()).ready else None,
    )


class GridSensor[DataT](GridCoordinatorEntity[DataT], SensorEntity):
    """Expose a coordinator-backed value and optional attributes."""

    _unrecorded_attributes = frozenset({"forecast", "plan"})
    entity_description: GridSensorDescription[DataT]

    def __init__(
        self,
        entry: GridConfigEntry,
        coordinator: DataUpdateCoordinator[DataT] | DataUpdateCoordinator[DataT | None],
        description: GridSensorDescription[DataT],
    ) -> None:
        """Set stable registry identity under the optimizer service."""
        super().__init__(entry, coordinator, description)

    @property
    @override
    def native_value(self) -> str | float | datetime | None:
        data: DataT | None = self.coordinator.data_or_none
        assert data is not None
        return self.entity_description.value_fn(data)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        if (attr_fn := self.entity_description.attr_fn) is None:
            return None
        data: DataT | None = self.coordinator.data_or_none
        assert data is not None
        return attr_fn(data)


class GridPriceFeedSensor(GridSensor[MarketSnapshot]):
    """Exclude the full price schedule from Recorder state history."""

    _unrecorded_attributes = frozenset({"prices"})


class GridSignalSensor(GridEntity, SensorEntity):
    """Update on tracker changes and optionally on coordinator refreshes."""

    _attr_should_poll = False

    def __init__(
        self,
        entry: GridConfigEntry,
        description: SensorEntityDescription,
        signal: SignalType[()],
        value_fn: Callable[[], float | datetime | None],
        attr_fn: Callable[[], dict[str, object] | None] | None = None,
        last_reset_fn: Callable[[], datetime | None] | None = None,
        *,
        update_coordinator: GridCoordinator | None = None,
    ) -> None:
        self._set_identity(entry, description)
        self._signal = signal
        self._value_fn = value_fn
        self._attr_fn = attr_fn
        self._last_reset_fn = last_reset_fn
        self._update_coordinator = update_coordinator

    @override
    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._signal, self.async_write_ha_state)
        )
        if self._update_coordinator is not None:
            self.async_on_remove(
                self._update_coordinator.async_add_listener(self.async_write_ha_state)
            )

    @property
    @override
    def native_value(self) -> float | datetime | None:
        return self._value_fn()

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        return self._attr_fn() if self._attr_fn is not None else None

    @property
    @override
    def last_reset(self) -> datetime | None:
        return self._last_reset_fn() if self._last_reset_fn is not None else None
