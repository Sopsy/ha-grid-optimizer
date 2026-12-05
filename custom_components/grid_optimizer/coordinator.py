"""Read Home Assistant inputs and run the solver off the event loop."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, tzinfo
from functools import partial
from typing import NotRequired, TypedDict, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    EventStateReportedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DEFAULT_LOW_CELL_VOLTAGE, DOMAIN
from .forecast import (
    LiveAverage,
    PricedInterval,
    Tariff,
    Workdays,
    build_slots,
    is_workday,
    number,
    price_intervals,
    timestamp,
)
from .full_charge import FullChargeTracker
from .load import (
    LoadProfile,
    PowerForecast,
    PowerForecasts,
    StoredSample,
    quarter_start,
)
from .load_heat import QUARTER
from .load_weather import LoadWeather, SunCalibration, WeatherContext, irradiance_wm2
from .market import MarketPrices
from .optimizer import EPS, Battery, Dispatch, NoPlanError, Plan, optimize
from .repairs import NordPoolSourceStatus, async_sync_nordpool_issue
from .savings import Savings, estimate_savings

_LOGGER = logging.getLogger(__name__)
_CALENDAR_TTL = timedelta(minutes=30)
_INPUT_STARTUP_GRACE = 10
_SOLAR_HISTORY = QUARTER + timedelta(minutes=20)

type GridConfigEntry = ConfigEntry[GridCoordinator]


class LoadStorage(TypedDict):
    """Profile data scoped to its source sensor and time zone."""

    source: str
    zone: str
    weather: str | None
    heat: NotRequired[str | None]
    heating_meter: NotRequired[str | None]
    heating: NotRequired[Sequence[tuple[float, float]]]
    solar_sources: NotRequired[Sequence[str | None]]
    sun_calibration: NotRequired[SunCalibration]
    samples: Sequence[StoredSample]


def load_store(hass: HomeAssistant, entry_id: str) -> Store[LoadStorage]:
    """Return the Home Assistant store for this entry's forecast profile."""
    return Store(hass, 1, f"{DOMAIN}.load.{entry_id}")


@dataclass(frozen=True, slots=True)
class GridData:
    """Published market data and the plan, when dispatch is possible."""

    prices: tuple[PricedInterval, ...]
    prices_updated_at: datetime
    plan: Plan | None
    effective_capacity: float | None
    forecasts: PowerForecasts
    savings: Savings | None = None

    def current_price(self, now: datetime) -> PricedInterval | None:
        """Return the price for the current delivery interval."""
        return next(
            (price for price in self.prices if price.start <= now < price.end), None
        )


class GridCoordinator(DataUpdateCoordinator[GridData]):
    """Build a rolling plan from published prices and live inputs."""

    config_entry: GridConfigEntry

    def __init__(self, hass: HomeAssistant, entry: GridConfigEntry) -> None:
        """Initialize the load store and market caches for this entry."""
        super().__init__(hass, _LOGGER, config_entry=entry, name=entry.title)
        self.settings = {**entry.data, **entry.options}
        self.full_charge = FullChargeTracker(
            hass,
            entry,
            self.settings["soc"],
            self.settings.get("min_cell_voltage"),
            self.settings.get("low_cell_voltage", DEFAULT_LOW_CELL_VOLTAGE),
        )
        self.load_entity_id = self.settings["load"]
        self.heat_entity_id = self.settings.get("heat_power")
        self._heating_meter_id = self.settings.get("heating_energy")
        self._pv_power_id = self.settings.get("pv_power")
        self._irradiance_id = self.settings.get("solar_irradiance")
        self._solar_sources = self._irradiance_id, self._pv_power_id
        self._live_pv = LiveAverage(_SOLAR_HISTORY)
        self._live_irradiance = LiveAverage(_SOLAR_HISTORY, timedelta(minutes=10))
        self._weather_id = self.settings.get("weather")
        outdoor_temperature_id = self.settings.get("outdoor_temperature")
        self._weather = (
            LoadWeather(hass, self._weather_id, outdoor_temperature_id)
            if self._weather_id or outdoor_temperature_id or any(self._solar_sources)
            else None
        )
        self._load_store = load_store(hass, entry.entry_id)
        self._load_dirty = False
        entry.async_on_unload(self._async_save_load)
        self._workdays: tuple[datetime, Workdays] | None = None

    @override
    async def _async_setup(self) -> None:
        await self.full_charge.async_setup()
        oslo = await dt_util.async_get_time_zone("Europe/Oslo")
        if oslo is None:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="market_time_zone"
            )
        self._market = MarketPrices(
            self.hass,
            self.config_entry.entry_id,
            self.settings["nordpool_entry"],
            self.settings["area"],
            oslo,
        )
        await self._market.async_load(dt_util.utcnow())
        zone = dt_util.get_default_time_zone()
        stored = await self._load_store.async_load()
        samples = (
            stored.get("samples")
            if stored is not None
            and stored.get("source") == self.load_entity_id
            and stored.get("zone") == str(zone)
            else None
        )
        weather_changed = bool(stored and stored.get("weather") != self._weather_id)
        heat_changed = bool(stored and stored.get("heat") != self.heat_entity_id)
        heating_changed = bool(
            stored and stored.get("heating_meter") != self._heating_meter_id
        )
        sun_changed = bool(
            stored
            and tuple(stored.get("solar_sources", (None, None))) != self._solar_sources
        )
        if stored and self._weather and not (sun_changed or weather_changed):
            self._weather.calibration = stored.get("sun_calibration", (0, 0, 0, 0))
        heating = (
            dict(stored.get("heating", ()))
            if stored and samples is not None and not heating_changed
            else None
        )
        self._load = LoadProfile(zone, samples, heating)
        if weather_changed or heat_changed or sun_changed:
            self._load.samples = [
                (
                    at,
                    kw,
                    workday,
                    None if weather_changed else temp,
                    None if weather_changed or sun_changed else sun,
                    None if heat_changed else heat,
                )
                for at, kw, workday, temp, sun, heat in self._load.samples
            ]
        expired = self._load.prune(dt_util.utcnow())
        if expired or (
            stored
            and (
                samples is None
                or weather_changed
                or heat_changed
                or sun_changed
                or heating_changed
            )
        ):
            self._load_changed()
        await self._async_wait_for_inputs()
        if self._pv_power_id:
            self._async_track_meter(
                self._pv_power_id,
                self._live_pv.observe,
                partial(self._optional_power_kw, "pv_power"),
            )
        if self._irradiance_id:
            self._async_track_meter(
                self._irradiance_id, self._live_irradiance.observe, self._irradiance
            )
        if self._heating_meter_id:
            self._async_track_meter(
                self._heating_meter_id, self._observe_heating, self._heating_energy
            )

    def _load_data(self) -> LoadStorage:
        stored: LoadStorage = {
            "source": self.load_entity_id,
            "zone": str(self._load.zone),
            "weather": self._weather_id,
            "heat": self.heat_entity_id,
            "heating_meter": self._heating_meter_id,
            "heating": list(self._load.heating.items()),
            "solar_sources": self._solar_sources,
            "samples": self._load.samples.copy(),
        }
        if self._weather:
            stored["sun_calibration"] = self._weather.calibration
        return stored

    def _load_changed(self) -> None:
        self._load_dirty = True
        self._load_store.async_delay_save(self._load_data, 60)

    async def _async_save_load(self) -> None:
        if self._load_dirty:
            await self._load_store.async_save(self._load_data())

    @callback
    def async_observe_load(self, now: datetime) -> bool:
        """Sample actual household power; return whether its availability changed."""
        kw = self._load_kw()
        was_available = self._load.latest_kw is not None
        if self._load.observe(
            now,
            kw,
            self._load_workday,
            self._observed_weather if self._weather else None,
            self._heat_kw() if self.heat_entity_id else None,
        ):
            self._load_changed()
        return was_available != (kw is not None)

    def _load_kw(self) -> float | None:
        return self._optional_power_kw("load", UnitOfPower.WATT)

    def _heat_kw(self) -> float | None:
        return self._optional_power_kw("heat_power")

    def _heating_energy(self) -> float | None:
        try:
            state = self._state("heating_energy")
            kwh = number(state.state)
        except UpdateFailed, ValueError:
            return None
        unit = state.attributes.get("unit_of_measurement")
        if kwh >= 0 and unit == UnitOfEnergy.WATT_HOUR:
            return kwh / 1000
        return kwh if kwh >= 0 and unit == UnitOfEnergy.KILO_WATT_HOUR else None

    def _observe_heating(
        self, at: datetime, kwh: float | None, _previous_report: datetime | None
    ) -> None:
        if self._load.observe_heating(at, kwh):
            self._load_changed()

    def _async_track_meter(
        self,
        entity_id: str,
        observe: Callable[[datetime, float | None, datetime | None], None],
        read: Callable[[], float | None],
    ) -> None:
        observe(dt_util.utcnow(), read(), None)

        @callback
        def changed(event: Event[EventStateChangedData]) -> None:
            previous, state = event.data["old_state"], event.data["new_state"]
            observe(
                state.last_reported if state else event.time_fired,
                read(),
                previous.last_reported if previous else None,
            )

        @callback
        def reported(event: Event[EventStateReportedData]) -> None:
            now = event.data["last_reported"]
            observe(now, read(), event.data["old_last_reported"])

        self.config_entry.async_on_unload(
            async_track_state_change_event(self.hass, entity_id, changed)
        )
        self.config_entry.async_on_unload(
            async_track_state_report_event(self.hass, entity_id, reported)
        )

    def _irradiance(self) -> float | None:
        return irradiance_wm2(self.hass.states.get(self.settings["solar_irradiance"]))

    def _last_report(self, entity_id: str | None) -> datetime | None:
        state = self.hass.states.get(entity_id) if entity_id else None
        return state.last_reported if state else None

    def _observed_weather(self, midpoint: datetime) -> WeatherContext:
        assert self._weather is not None
        end = midpoint + QUARTER / 2
        return self._weather.observed(
            midpoint,
            self._live_irradiance.average(
                end, self._last_report(self._irradiance_id), QUARTER
            ),
            self._live_pv.average(end, self._last_report(self._pv_power_id), QUARTER),
        )

    def _live_solar_kw(self, now: datetime) -> float | None:
        if self._pv_power_id is None or self._optional_power_kw("pv_power") is None:
            return None
        reported = self._last_report(self._pv_power_id)
        return (
            self._live_pv.average(now, reported)
            if reported and reported <= now
            else None
        )

    def _optional_power_kw(
        self, key: str, default_unit: UnitOfPower | None = None
    ) -> float | None:
        try:
            return self._power_kw(key, default_unit)
        except UpdateFailed, TypeError, ValueError:
            return None

    def _power_kw(
        self,
        key: str,
        default_unit: UnitOfPower | None = None,
        *,
        dc_to_ac: float | None = None,
    ) -> float:
        state = self._state(key)
        unit = state.attributes.get("unit_of_measurement", default_unit)
        try:
            value = number(state.state)
        except ValueError:
            value = -1
        if value >= 0:
            if unit == UnitOfPower.WATT:
                return value / 1000
            if unit == UnitOfPower.KILO_WATT:
                return value
            if dc_to_ac is not None and unit == UnitOfElectricCurrent.AMPERE:
                return number(value * (self._battery_voltage() / 1000) * dc_to_ac)
        units = "W, kW or A" if dc_to_ac is not None else "W or kW"
        raise ValueError(
            f"Expected a non-negative reading in {units} from {state.entity_id}; "
            f"got {state.state!r} (unit: {unit!r})"
        )

    def _battery_voltage(self) -> float:
        if "battery_voltage" not in self.settings:
            raise ValueError("Current limits in A require a battery voltage sensor")
        state = self._state("battery_voltage")
        voltage = number(state.state)
        if voltage <= 0 or state.attributes.get("unit_of_measurement") != (
            UnitOfElectricPotential.VOLT
        ):
            raise ValueError(
                f"Expected positive battery voltage in V from {state.entity_id}"
            )
        return voltage

    def _live_limit_kw(self, key: str, dc_to_ac: float = 1.0) -> float | None:
        if key not in self.settings:
            return None
        return self._power_kw(key, dc_to_ac=dc_to_ac)

    def _live_limits(self) -> tuple[float | None, float | None]:
        return (
            self._live_limit_kw("live_charge_limit"),
            self._live_limit_kw(
                "live_discharge_limit", self.settings["discharge_efficiency"] / 100
            ),
        )

    @callback
    def async_check_dispatch(self) -> None:
        """Withdraw an unusable recommendation without running the solver."""
        data = self.data_or_none
        if not self.last_update_success or data is None or data.plan is None:
            return
        step = data.plan.steps[0]
        if dt_util.utcnow() >= step.slot.end:
            return
        capacity = None
        try:
            capacity = self._effective_capacity()
            self._check_dispatch(step)
        except (UpdateFailed, TypeError, ValueError) as err:
            _LOGGER.warning("Dispatch unavailable: %s", err)
            self.async_set_updated_data(
                replace(data, plan=None, effective_capacity=capacity, savings=None)
            )

    def _check_dispatch(self, step: Dispatch) -> None:
        if self._load.latest_kw is None:
            raise UpdateFailed("Household power is unavailable or invalid")
        soc = self._battery_soc()
        cell_low = self._cell_low()
        floor = max(self.settings["minimum_soc"], self.full_charge.low_cell_floor)
        if step.discharge_kw > EPS and (cell_low or soc <= floor):
            raise UpdateFailed(
                "Battery is at its discharge floor or cell voltage is low"
            )
        charge, discharge = self._live_limits()
        if (charge is not None and step.charge_kw > charge + EPS) or (
            discharge is not None and step.discharge_kw > discharge + EPS
        ):
            raise UpdateFailed("Planned battery power exceeds a live BMS limit")

    def _load_workday(self, at: datetime) -> bool:
        return is_workday(
            at, self._load.zone, self._workdays[1] if self._workdays else None
        )

    def _state(self, key: str) -> State:
        entity_id = self.settings[key]
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            raise UpdateFailed(f"Input {entity_id} is unavailable")
        return state

    async def _async_workdays(self, now: datetime, zone: tzinfo) -> Workdays:
        if (entity_id := self.settings.get("workday_calendar")) is None:
            return None
        retry_at = now
        try:
            self._state("workday_calendar")
            if self._workdays is not None and now < self._workdays[0]:
                return self._workdays[1]
            retry_at = now + timedelta(minutes=5)
            # The current market day can start on the previous Home Assistant date.
            yesterday = now.astimezone(zone).date() - timedelta(days=1)
            start = datetime.combine(yesterday, time.min, zone)
            async with asyncio.timeout(15):
                response = await self.hass.services.async_call(
                    "calendar",
                    "get_events",
                    {
                        "start_date_time": start.isoformat(),
                        "end_date_time": (start + timedelta(days=4)).isoformat(),
                    },
                    target={"entity_id": entity_id},
                    blocking=True,
                    return_response=True,
                )
            result = response.get(entity_id) if response else None
            events = result.get("events") if isinstance(result, dict) else None
            if not isinstance(events, list):
                raise ValueError("Expected a list of calendar events")
            intervals = []
            for event in events:
                if (
                    not isinstance(event, dict)
                    or not isinstance(begin := event.get("start"), str)
                    or not isinstance(end := event.get("end"), str)
                ):
                    raise ValueError("Expected a calendar event with start and end")
                interval = timestamp(begin, zone), timestamp(end, zone)
                if interval[0] >= interval[1]:
                    raise ValueError("Calendar returned an invalid event interval")
                intervals.append(interval)
            workdays = tuple(intervals)
        except (
            Exception
        ) as err:  # Calendar providers can raise provider-specific errors.
            if self._workdays is None or self._workdays[1] is not None:
                _LOGGER.warning(
                    "Workday calendar %s failed; using Monday to Friday: %s",
                    entity_id,
                    str(err) or type(err).__name__,
                )
            self._workdays = (retry_at, None)
            return None
        if self._workdays is not None and self._workdays[1] is None:
            _LOGGER.info("Workday calendar %s recovered", entity_id)
        self._workdays = (now + _CALENDAR_TTL, workdays)
        return workdays

    @override
    async def _async_update_data(self) -> GridData:
        if (
            async_sync_nordpool_issue(self.hass, self.config_entry)
            is not NordPoolSourceStatus.VALID
        ):
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="market_source_invalid"
            )
        settings = self.settings
        now = dt_util.utcnow()
        self.async_observe_load(now)
        if self._load.prune(now):
            self._load_changed()
        zone = dt_util.get_default_time_zone()
        tariff = Tariff(
            settings["buy_fee"],
            settings["tax"],
            settings["day_transfer"],
            settings["night_transfer"],
            settings["vat_percent"],
            settings["sell_fee"],
        )
        try:
            market, updated_at = await self._market.async_prices(now)
            workdays = await self._async_workdays(now, zone)
            prices = price_intervals(market, zone, tariff, workdays)
        except (
            HomeAssistantError,
            TimeoutError,
            KeyError,
            TypeError,
            ValueError,
        ) as err:
            _LOGGER.debug("Could not update Nord Pool prices", exc_info=True)
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="market_update_failed"
            ) from err
        if not prices or updated_at is None:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="market_prices_missing"
            )

        if self._weather:
            await self._weather.async_refresh(now)
        now = dt_util.utcnow()
        self.async_observe_load(now)
        end = max(now + timedelta(days=2), prices[-1].end)
        profile = self._load.snapshot()
        if self._heating_meter_id and self._heating_energy() is None:
            profile.heating.clear()
        weather: dict[datetime, tuple[float | None, float | None]] = {}
        if self._weather:
            start = quarter_start(now) + QUARTER / 2
            weather[start] = self._weather.current(start)
            start += QUARTER
            while start - QUARTER / 2 < end:
                weather[start] = self._weather.forecast(start)
                start += QUARTER
        forecasts = await self.hass.async_add_executor_job(
            partial(
                profile.forecast,
                now,
                end,
                partial(is_workday, zone=zone, workdays=workdays),
                (lambda at: weather.get(at, (None, None))) if weather else None,
            )
        )
        capacity = None
        try:
            capacity = self._effective_capacity()
            if profile.latest_kw is None or self._load.latest_kw is None:
                raise UpdateFailed("Household power is unavailable or invalid")
            plan, savings = await self._async_plan(
                prices, now, capacity, forecasts.load
            )
            # Inputs can change while the solver is running in the executor.
            capacity = None
            capacity = self._effective_capacity()
            self._check_dispatch(plan.steps[0])
        except (
            HomeAssistantError,
            KeyError,
            TypeError,
            ValueError,
            NoPlanError,
        ) as err:
            if self.data_or_none is None or self.data.plan is not None:
                _LOGGER.warning("Dispatch unavailable: %s", err)
            plan = None
            savings = None
        else:
            if self.data_or_none is not None and self.data.plan is None:
                _LOGGER.info("Dispatch recovered")
        return GridData(prices, updated_at, plan, capacity, forecasts, savings)

    async def _async_wait_for_inputs(self) -> None:
        readers: dict[str, Callable[[], object]] = {
            "soc": self._battery_soc,
            "load": self._load_kw,
            "heat_power": self._heat_kw,
            "heating_energy": self._heating_energy,
            "battery_health": self._effective_capacity,
            "min_cell_voltage": self._cell_low,
            "live_charge_limit": partial(self._live_limit_kw, "live_charge_limit"),
            "live_discharge_limit": partial(
                self._live_limit_kw, "live_discharge_limit"
            ),
            "pv_forecast": self._solar_forecast,
            "pv_power": partial(self._optional_power_kw, "pv_power"),
            "solar_irradiance": self._irradiance,
            "workday_calendar": partial(self._state, "workday_calendar"),
            "outdoor_temperature": partial(self._state, "outdoor_temperature"),
            "weather": partial(self._state, "weather"),
        }
        configured = {
            key: read for key, read in readers.items() if key in self.settings
        }
        ready = asyncio.Event()

        @callback
        def check_inputs(_event: Event[EventStateChangedData] | None = None) -> None:
            try:
                if any(read() is None for read in configured.values()):
                    return
            except UpdateFailed, KeyError, TypeError, ValueError:
                return
            ready.set()

        check_inputs()
        if ready.is_set():
            return
        entities = {self.settings[key] for key in configured}
        if voltage := self.settings.get("battery_voltage"):
            entities.add(voltage)
        unsubscribe = async_track_state_change_event(self.hass, entities, check_inputs)
        try:
            await asyncio.wait_for(ready.wait(), _INPUT_STARTUP_GRACE)
        except TimeoutError:
            pass
        finally:
            unsubscribe()

    def _battery_soc(self) -> float:
        soc = number(self._state("soc").state)
        if not 0 <= soc <= 100:
            raise ValueError("Expected battery SOC in 0–100%")
        return soc

    def _cell_low(self) -> bool:
        if (low := self.full_charge.cell_low) is None:
            raise UpdateFailed(
                f"Invalid or unavailable minimum cell voltage from "
                f"{self.settings['min_cell_voltage']}; expected V or mV"
            )
        return low

    def _effective_capacity(self) -> float:
        capacity = number(self.settings["capacity"])
        if "battery_health" not in self.settings:
            return capacity
        state = self._state("battery_health")
        health = number(state.state)
        unit = state.attributes.get("unit_of_measurement")
        if unit != PERCENTAGE or not 0 < health <= 100:
            raise ValueError(
                f"Expected battery health above 0 and at most 100% from "
                f"{state.entity_id}; got {state.state!r} (unit: {unit!r})"
            )
        return capacity * (health / 100)

    def _solar_forecast(self) -> list[tuple[datetime, float]]:
        if "pv_forecast" not in self.settings:
            return []
        forecast = self._state("pv_forecast").attributes["forecast"]
        return sorted(
            {
                timestamp(row["datetime"]): max(0, number(row["watts"]) / 1000)
                for row in forecast
            }.items()
        )

    async def _async_plan(
        self,
        prices: tuple[PricedInterval, ...],
        now: datetime,
        capacity: float,
        load: PowerForecast,
    ) -> tuple[Plan, Savings | None]:
        settings = self.settings
        soc = self._battery_soc()
        solar = self._solar_forecast()
        cell_low = self._cell_low()
        cell_floor = self.full_charge.low_cell_floor

        live_charge_kw, live_discharge_kw = self._live_limits()
        battery = Battery(
            capacity=capacity,
            initial_soc=soc,
            minimum_soc=max(settings["minimum_soc"], cell_floor),
            terminal_soc=settings["terminal_soc"],
            inverter_kw=settings["inverter_kw"],
            charge_kw=settings["charge_kw"],
            absorption_kw=settings["absorption_kw"],
            import_kw=settings["import_kw"],
            export_kw=settings["export_kw"],
            charge_efficiency=settings["charge_efficiency"] / 100,
            discharge_efficiency=settings["discharge_efficiency"] / 100,
            wear=settings["wear"],
            maintenance_due=self.full_charge.due(
                now, settings.get("full_charge_interval_days", 0)
            ),
            live_charge_kw=live_charge_kw,
            live_discharge_kw=0 if cell_low else live_discharge_kw,
        )
        slots = build_slots(
            prices,
            now,
            load,
            battery.inverter_kw,
            solar,
            live_pv_kw=self._live_solar_kw(now),
        )
        plan = await self.hass.async_add_executor_job(optimize, slots, battery)
        if (cell_low, cell_floor) != (
            self.full_charge.cell_low,
            self.full_charge.low_cell_floor,
        ):
            raise UpdateFailed("Minimum cell voltage guard changed while planning")
        return plan, estimate_savings(plan, battery)
