"""Read Home Assistant inputs and run the solver off the event loop."""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta, tzinfo
from functools import partial
from typing import Any, NotRequired, TypedDict, cast, override

from astral.sun import elevation  # type: ignore[import-untyped]
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    PERCENTAGE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfPower,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_utc_time_change,
)
from homeassistant.helpers.sun import get_astral_observer
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util

from .battery_cost import BatteryCostTracker, CostEstimate
from .battery_estimates import BatteryEstimates, backup_runtime, time_to_full
from .const import DOMAIN, GRID_METERS, entry_settings
from .forecast import (
    PV_MAX_AGE,
    LiveAverage,
    Price,
    PricedInterval,
    SolarForecast,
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
    LoadSample,
    PowerForecast,
    PowerForecasts,
    quarter_start,
)
from .load_heat import QUARTER
from .load_weather import (
    LoadWeather,
    SunCalibration,
    WeatherContext,
    irradiance_wm2,
    temperature_celsius,
)
from .market import MarketPrices, MarketSnapshot
from .meter import async_track_meter, energy_kwh, power_kw, sensor_number
from .optimizer import Battery, NoPlanError, Plan, optimize
from .repairs import NordPoolSourceStatus, async_sync_nordpool_issue
from .savings import SavingsTracker
from .storage import DelayedStore

_LOGGER = logging.getLogger(__name__)
_CALENDAR_TTL = timedelta(minutes=30)
_SOLAR_HISTORY = QUARTER + timedelta(minutes=20)
_COST_POWER_MAX_AGE = timedelta(minutes=5)
_COST_RETENTION = timedelta(minutes=10)
_SNAPSHOT_INPUTS = (
    "soc",
    "load",
    "battery_health",
    "min_cell_voltage",
    "battery_power",
    "heat_power",
    "outdoor_temperature",
    "pv_forecast",
    "pv_power",
    "weather",
    "workday_calendar",
)

type GridConfigEntry = ConfigEntry[GridCoordinator]


class LoadStorage(TypedDict):
    """Stored household load profile data and its source metadata."""

    source: str
    zone: str
    weather: str | None
    heat: str | None
    heating_meter: str | None
    solar_sources: Sequence[str | None]
    inverted: NotRequired[list[str]]
    heating: Sequence[tuple[float, float]]
    sun_calibration: SunCalibration
    samples: Sequence[LoadSample]


@dataclass(frozen=True, slots=True)
class GridData:
    """Published forecasts and the plan, when dispatch is possible."""

    plan: Plan | None
    effective_capacity: float | None
    forecasts: PowerForecasts
    solar: SolarForecast | None
    rated_capacity: float = 0.0
    battery_estimates: BatteryEstimates = field(default_factory=BatteryEstimates)
    battery_cost: CostEstimate = field(default_factory=CostEstimate)


class GridCoordinator(DataUpdateCoordinator[GridData]):
    """Build a rolling plan from published prices and live inputs."""

    config_entry: GridConfigEntry

    def __init__(self, hass: HomeAssistant, entry: GridConfigEntry) -> None:
        """Initialize the load store and market caches for this entry."""
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=entry.title, always_update=False
        )
        self.settings = entry_settings(entry)
        self.market_data = DataUpdateCoordinator[MarketSnapshot | None](
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{entry.title} prices",
            always_update=False,
        )
        self._battery_power_id: str | None = self.settings.get("battery_power")
        self.full_charge = FullChargeTracker(hass, entry)
        self._heating_meter_id: str | None = self.settings.get("heating_energy")
        self.savings = (
            SavingsTracker(hass, entry)
            if all(self.settings.get(key) for key in GRID_METERS)
            else None
        )
        self._pv_power_id: str | None = self.settings.get("pv_power")
        self.battery_cost = (
            BatteryCostTracker(hass, entry) if self._battery_power_id else None
        )
        self._live_battery = LiveAverage(_COST_RETENTION, _COST_POWER_MAX_AGE)
        self._live_load = LiveAverage(_COST_RETENTION, _COST_POWER_MAX_AGE)
        self._read_load = partial(
            power_kw,
            default_unit=UnitOfPower.WATT,
            invert=self.settings.get("invert_load", False),
        )
        self._read_pv = partial(
            power_kw, invert=self.settings.get("invert_pv_power", False)
        )
        self._irradiance_id: str | None = self.settings.get("solar_irradiance")
        self._live_pv = LiveAverage(_SOLAR_HISTORY, _COST_POWER_MAX_AGE)
        self._live_irradiance = LiveAverage(_SOLAR_HISTORY, timedelta(minutes=10))
        weather_id: str | None = self.settings.get("weather")
        outdoor_temperature_id: str | None = self.settings.get("outdoor_temperature")
        self._weather = (
            LoadWeather(hass, weather_id, outdoor_temperature_id)
            if any(
                (
                    weather_id,
                    outdoor_temperature_id,
                    self._irradiance_id,
                    self._pv_power_id,
                )
            )
            else None
        )
        self._load_store = DelayedStore(hass, entry, "load", self._load_data)
        self._workdays: tuple[datetime, Workdays] | None = None
        self._market_cache: (
            tuple[tuple[list[Price], datetime, Workdays, bool, tzinfo], MarketSnapshot]
            | None
        ) = None
        self._unready: set[str] = set()
        self._refresh_task: asyncio.Task[None] | None = None
        self._refresh_again = False
        self._activating = False
        self._boot_dispatch_pending = True
        self._dispatch_logged_unavailable = False

    @override
    async def _async_setup(self) -> None:
        await self.full_charge.async_setup()
        if self.savings is not None:
            await self.savings.async_load()
        if self.battery_cost is not None:
            await self.battery_cost.async_load()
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
        await self._async_restore_load()
        for entity, observe, read in (
            (
                self._battery_power_id,
                self._live_battery.observe,
                self.full_charge.read_power,
            ),
            (self.settings["load"], self._live_load.observe, self._read_load),
            (self._pv_power_id, self._live_pv.observe, self._read_pv),
            (self._irradiance_id, self._live_irradiance.observe, irradiance_wm2),
            (self._heating_meter_id, self._observe_heating, energy_kwh),
        ):
            if entity:
                async_track_meter(self.hass, self.config_entry, entity, read, observe)

    @callback
    def async_start_listeners(self) -> None:
        """Start observing inputs and refreshing on five-minute UTC boundaries."""
        hass = self.hass
        entry = self.config_entry
        load_entities = {self.settings["load"], self.settings.get("heat_power")} - {
            None
        }
        watched = {
            entity for key in _SNAPSHOT_INPUTS if (entity := self.settings.get(key))
        }

        async def refresh(now: datetime) -> None:
            if now.minute % 15 == 0:
                self._publish_market(dt_util.utcnow(), self.market_data.data_or_none)
            await self.async_refresh()

        @callback
        def input_changed(event: Event[EventStateChangedData]) -> None:
            entity_id = event.data["entity_id"]
            if entity_id in load_entities:
                self.async_observe_load(dt_util.utcnow())
            ready = [
                key
                for key in self._unready
                if self.settings.get(key) == entity_id and self._input_ready(key)
            ]
            if ready:
                self._activate_inputs(ready)

        entry.async_on_unload(self._cancel_activation)
        entry.async_on_unload(
            async_track_state_change_event(hass, watched, input_changed)
        )
        entry.async_on_unload(
            async_track_utc_time_change(hass, refresh, minute=range(0, 60, 5), second=0)
        )
        # Activate any inputs that came online between first_refresh and platform setup.
        if ready := [key for key in self._unready if self._input_ready(key)]:
            self.async_observe_load(dt_util.utcnow())
            self._activate_inputs(ready)

    @callback
    def _cancel_activation(self) -> None:
        self._refresh_again = False
        if self._refresh_task is not None:
            self._refresh_task.cancel()

    @callback
    def _activate_inputs(self, ready: list[str]) -> None:
        self._unready.difference_update(ready)
        self._refresh_again = True
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self.config_entry.async_create_task(
                self.hass,
                self._async_run_refresh(),
                f"{self.name} input activation",
                eager_start=False,
            )

    async def _async_run_refresh(self) -> None:
        self._activating = True
        try:
            while self._refresh_again:
                self._refresh_again = False
                await self.async_refresh()
        finally:
            self._activating = False

    def _pv_power_ready(self, now: datetime) -> bool:
        if self._pv_power_id is None:
            return True
        state = self.hass.states.get(self._pv_power_id)
        if self._read_pv(state) is not None:
            return True
        return (
            state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        ) and cast("float", elevation(get_astral_observer(self.hass), now)) <= 0

    def _battery_power_ready(self) -> bool:
        return (
            self._battery_power_id is None
            or self.full_charge.read_power(self.hass.states.get(self._battery_power_id))
            is not None
        )

    def _input_ready(self, key: str, now: datetime | None = None) -> bool:
        if not (entity_id := self.settings.get(key)):
            return True
        state = self.hass.states.get(entity_id)
        if key == "soc":
            return self.full_charge.read_soc() is not None
        if key == "load":
            return self._read_load(state) is not None
        if key == "battery_health":
            return self._effective_capacity() is not None
        if key == "min_cell_voltage":
            return self.full_charge.cell_low is not None
        if key == "battery_power":
            return self.full_charge.read_power(state) is not None
        if key == "heat_power":
            return self._heat_kw() is not None
        if key == "outdoor_temperature":
            return temperature_celsius(state) is not None
        if key == "pv_forecast":
            return (
                state is not None
                and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
                and isinstance(state.attributes.get("forecast"), (list, tuple))
            )
        if key == "pv_power":
            return self._pv_power_ready(now or dt_util.utcnow())
        return state is not None and state.state not in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        )

    @callback
    def _publish_market(self, now: datetime, market: MarketSnapshot | None) -> None:
        previous = self.market_data.data_or_none
        if market is not None:
            price = next((p for p in market.prices if p.start <= now < p.end), None)
            market = replace(market, current_price=price)
        if market != previous:
            self.market_data.async_set_updated_data(market)

    async def _async_restore_load(self) -> None:
        zone = dt_util.get_default_time_zone()
        self._load = LoadProfile(zone)
        changed = False
        try:
            if stored := await self._load_store.async_load():
                scope = self._load_scope(zone)
                sign_changed = set(stored.get("inverted", [])) ^ set(scope["inverted"])
                samples = (
                    stored["samples"]
                    if stored["source"] == scope["source"]
                    and stored["zone"] == scope["zone"]
                    and "load" not in sign_changed
                    else None
                )
                weather_changed = stored["weather"] != scope["weather"]
                heat_changed = (
                    stored["heat"] != scope["heat"] or "heat_power" in sign_changed
                )
                heating_changed = stored["heating_meter"] != scope["heating_meter"]
                sun_changed = (
                    tuple(stored["solar_sources"]) != scope["solar_sources"]
                    or "pv_power" in sign_changed
                )
                if self._weather and not (sun_changed or weather_changed):
                    self._weather.calibration = stored["sun_calibration"]
                heating = (
                    dict(stored["heating"])
                    if samples is not None and not heating_changed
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
                changed = (
                    samples is None
                    or weather_changed
                    or heat_changed
                    or sun_changed
                    or heating_changed
                )
        except HomeAssistantError, OSError, KeyError, TypeError, ValueError:
            _LOGGER.warning("Could not restore household load profile", exc_info=True)
        if self._load.prune(dt_util.utcnow()) or changed:
            self._load_store.schedule()

    def _load_scope(self, zone: tzinfo) -> dict[str, Any]:
        return {
            "source": self.settings["load"],
            "zone": str(zone),
            "weather": self.settings.get("weather"),
            "heat": self.settings.get("heat_power"),
            "heating_meter": self._heating_meter_id,
            "solar_sources": (self._irradiance_id, self._pv_power_id),
            "inverted": [
                key
                for key in ("load", "heat_power", "pv_power")
                if self.settings.get(key) and self.settings.get(f"invert_{key}")
            ],
        }

    def _load_data(self) -> LoadStorage:
        return cast(
            "LoadStorage",
            {
                **self._load_scope(self._load.zone),
                "heating": list(self._load.heating.items()),
                "samples": self._load.samples.copy(),
                "sun_calibration": self._weather.calibration
                if self._weather
                else (0, 0, 0, 0),
            },
        )

    @callback
    def async_observe_load(self, now: datetime) -> None:
        """Sample actual household power and external heat."""
        kw = self._read_load(self.hass.states.get(self.settings["load"]))
        workdays = self._workdays[1] if self._workdays else None
        if self._load.observe(
            now,
            kw,
            partial(is_workday, zone=self._load.zone, workdays=workdays),
            self._observed_weather if self._weather else None,
            self._heat_kw() if self.settings.get("heat_power") else None,
        ):
            self._load_store.schedule()

    def _heat_kw(self) -> float | None:
        kw = power_kw(
            self.hass.states.get(self.settings["heat_power"]),
            signed=True,
            invert=self.settings.get("invert_heat_power", False),
        )
        if kw is None or kw < -0.05:
            return None
        return kw if kw >= 0.05 else 0.0

    def _observe_heating(
        self, at: datetime, kwh: float | None, _previous_report: datetime | None
    ) -> None:
        if self._load.observe_heating(at, kwh):
            self._load_store.schedule()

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
        if (
            self._pv_power_id is None
            or self._read_pv(self.hass.states.get(self._pv_power_id)) is None
        ):
            return None
        reported = self._last_report(self._pv_power_id)
        return (
            self._live_pv.average(now, reported, max_age=PV_MAX_AGE)
            if reported and reported <= now
            else None
        )

    def _recent_state(self, entity_id: str, now: datetime) -> State | None:
        state = self.hass.states.get(entity_id)
        if state and timedelta(0) <= now - state.last_reported <= _COST_POWER_MAX_AGE:
            return state
        return None

    def _cost_solar_surplus_kw(
        self, now: datetime, window: timedelta | None
    ) -> float | None:
        if self._pv_power_id is None:
            return 0.0
        pv = (
            self._live_pv.average(now, self._last_report(self._pv_power_id), window)
            if window is not None
            else None
        )
        if pv is None:
            pv_state = self.hass.states.get(self._pv_power_id)
            current_pv = self._read_pv(pv_state)
            if current_pv is not None and (
                current_pv == 0.0
                or (
                    pv_state is not None
                    and timedelta(0)
                    <= now - pv_state.last_reported
                    <= _COST_POWER_MAX_AGE
                )
            ):
                pv = current_pv
            elif (
                pv_state is None or pv_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            ) and cast("float", elevation(get_astral_observer(self.hass), now)) <= 0:
                pv = 0.0
        if pv is None or pv == 0.0:
            return pv
        load_id = self.settings["load"]
        load = (
            self._live_load.average(now, self._last_report(load_id), window)
            if window is not None
            else None
        )
        if load is None:
            load = self._read_load(self._recent_state(load_id, now))
        return max(0.0, pv - load) if load is not None else None

    @callback
    def _update_battery_cost(
        self,
        now: datetime,
        prices: tuple[PricedInterval, ...],
        previous_market: MarketSnapshot | None,
    ) -> CostEstimate:
        tracker = self.battery_cost
        assert tracker is not None
        start = tracker.last_at
        window = (
            now - start
            if start is not None and timedelta(0) < now - start <= _COST_RETENTION
            else None
        )
        battery_kw = (
            self._live_battery.average(
                now, self._last_report(self._battery_power_id), window
            )
            if window is not None
            else None
        )
        if battery_kw is None and self._battery_power_id is not None:
            battery_kw = self.full_charge.read_power(
                self._recent_state(self._battery_power_id, now)
            )
        if previous_market is not None and previous_market.tariff_ready:
            # Reuse cached prices on failed refreshes or across midnight rollovers.
            prices = (
                tuple(
                    p
                    for p in previous_market.prices
                    if not prices or p.end <= prices[0].start
                )
                + prices
            )
        estimate = tracker.update(
            now,
            self.full_charge.read_soc(),
            battery_kw,
            self._cost_solar_surplus_kw(now, window),
            prices,
        )
        return (
            estimate
            if self._battery_power_ready() and self._pv_power_ready(now)
            else CostEstimate()
        )

    async def _async_workdays(
        self, now: datetime, zone: tzinfo
    ) -> tuple[Workdays, bool]:
        if (entity_id := self.settings.get("workday_calendar")) is None:
            return None, True
        retry_at = now
        try:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                if self.data_or_none is None or (
                    self._boot_dispatch_pending and self._activating
                ):
                    return None, False
                raise ValueError(f"Input {entity_id} is unavailable")
            if self._workdays is not None and now < self._workdays[0]:
                return self._workdays[1], self._workdays[1] is not None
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
                    "Workday calendar %s failed: %s",
                    entity_id,
                    str(err) or type(err).__name__,
                )
            self._workdays = (retry_at, None)
            return None, False
        if self._workdays is not None and self._workdays[1] is None:
            _LOGGER.info("Workday calendar %s recovered", entity_id)
        self._workdays = (now + _CALENDAR_TTL, workdays)
        return workdays, True

    @callback
    def _settle_market(
        self,
        now: datetime,
        market: MarketSnapshot | None,
        previous_market: MarketSnapshot | None,
    ) -> CostEstimate:
        prices = market.prices if market is not None and market.tariff_ready else ()
        cached_market = (
            previous_market if market is None or market.tariff_ready else None
        )
        self._publish_market(now, market)
        battery_cost = (
            self._update_battery_cost(now, prices, cached_market)
            if self.battery_cost is not None
            else CostEstimate()
        )
        if self.savings is not None:
            self.savings.async_update(now, self._load.samples, prices)
        return battery_cost

    @override
    async def _async_update_data(self) -> GridData:
        self._refresh_again = False
        now = dt_util.utcnow()
        zone = dt_util.get_default_time_zone()
        unready = {key for key in _SNAPSHOT_INPUTS if not self._input_ready(key, now)}
        self._unready = unready
        workdays, workdays_ready = await self._async_workdays(now, zone)
        if not workdays_ready:
            unready.add("workday_calendar")
        self.async_observe_load(now)
        if self._load.prune(now):
            self._load_store.schedule()
        previous_market = self.market_data.data_or_none
        try:
            market = await self._async_market_snapshot(
                now, zone, workdays, workdays_ready
            )
        except UpdateFailed:
            self._settle_market(now, None, previous_market)
            raise
        prices = market.prices
        battery_cost = self._settle_market(now, market, previous_market)

        if self._weather:
            await self._weather.async_refresh(now)
        now = dt_util.utcnow()
        unready.update(
            key for key in _SNAPSHOT_INPUTS if not self._input_ready(key, now)
        )
        profile = self._load.snapshot()
        forecasts = await self._async_forecast(
            profile,
            now,
            max(now + timedelta(days=2), prices[-1].end),
            zone,
            workdays,
            load_forecast_ready=(
                workdays_ready
                and all(
                    self._input_ready(key, now)
                    for key in ("heat_power", "outdoor_temperature", "weather")
                )
            ),
        )
        effective_capacity = self._effective_capacity()
        solar = self._solar_forecast()
        pv_power_ready = self._pv_power_ready(now)
        live_pv = self._live_solar_kw(now) if pv_power_ready else None
        soc = self.full_charge.read_soc()
        minimum_soc = self.effective_minimum_soc
        battery_power_ready = self._battery_power_ready()
        load_available = profile.latest_kw is not None
        if soc is None:
            unready.add("soc")
        if not load_available:
            unready.add("load")
        if effective_capacity is None:
            unready.add("battery_health")
        if minimum_soc is None:
            unready.add(
                "min_cell_voltage" if self.full_charge.cell_low is None else "soc"
            )
        if not battery_power_ready:
            unready.add("battery_power")
        if solar is None:
            unready.add("pv_forecast")
        if not pv_power_ready:
            unready.add("pv_power")
        if self.settings.get("heat_power") and not forecasts.heat:
            unready.add("heat_power")
        plan = await self._async_dispatch(
            market,
            now,
            effective_capacity,
            soc,
            minimum_soc,
            forecasts.load,
            load_available,
            solar,
            live_pv,
            pv_power_ready,
            battery_power_ready,
        )
        return GridData(
            plan,
            effective_capacity,
            forecasts,
            solar,
            rated_capacity=self.settings["capacity"],
            battery_estimates=self._battery_estimates(
                now,
                forecasts.load,
                load_available,
                effective_capacity,
                soc,
                minimum_soc,
                solar,
                live_pv,
                pv_power_ready,
                battery_power_ready,
            ),
            battery_cost=battery_cost,
        )

    def _battery_estimates(
        self,
        now: datetime,
        load: PowerForecast,
        load_available: bool,
        capacity: float | None,
        soc: float | None,
        minimum_soc: float | None,
        solar: SolarForecast | None,
        live_pv: float | None,
        pv_power_ready: bool,
        battery_power_ready: bool,
    ) -> BatteryEstimates:
        if (
            not load_available
            or soc is None
            or capacity is None
            or minimum_soc is None
            or (load_kw := load.get(quarter_start(now))) is None
        ):
            return BatteryEstimates()
        battery = self._battery(capacity, soc, minimum_soc)
        floor = self.settings.get("backup_minimum_soc", self.settings["minimum_soc"])
        use_solar = bool(self.settings.get("backup_solar", True))
        solar_ready = solar is not None and pv_power_ready
        runtime = (
            backup_runtime(
                replace(
                    battery, minimum_soc=max(floor, self.full_charge.low_cell_floor)
                ),
                now,
                load,
                solar if use_solar else None,
                live_pv if use_solar else None,
            )
            if not use_solar or solar_ready
            else None
        )
        full = None
        if solar_ready and battery_power_ready:
            assert solar is not None
            pv, clipping = solar.power(now, quarter_start(now) + QUARTER, live_pv)
            full = time_to_full(
                replace(battery, top_off_hours=self.full_charge.top_off_hours(now)),
                load_kw,
                pv - clipping,
            )
        return BatteryEstimates(runtime, full)

    async def _async_forecast(
        self,
        profile: LoadProfile,
        now: datetime,
        end: datetime,
        zone: tzinfo,
        workdays: Workdays,
        *,
        load_forecast_ready: bool = True,
    ) -> PowerForecasts:
        weather = self._weather.weather_at(now) if self._weather else None
        forecasts = await self.hass.async_add_executor_job(
            profile.forecast,
            now,
            end,
            partial(is_workday, zone=zone, workdays=workdays),
            weather,
        )
        return forecasts if load_forecast_ready else PowerForecasts({}, forecasts.heat)

    async def _async_dispatch(
        self,
        market: MarketSnapshot,
        now: datetime,
        capacity: float | None,
        soc: float | None,
        minimum_soc: float | None,
        load: PowerForecast,
        load_available: bool,
        solar: SolarForecast | None,
        live_pv: float | None,
        pv_power_ready: bool,
        battery_power_ready: bool,
    ) -> Plan | None:
        try:
            if not market.tariff_ready:
                raise NoPlanError("Workday calendar is unavailable or invalid")
            if soc is None:
                raise NoPlanError(
                    f"Invalid or unavailable SOC from {self.settings['soc']}; expected >0–100%"
                )
            if not load_available or not load:
                raise NoPlanError("Household power is unavailable or invalid")
            if capacity is None:
                raise NoPlanError("Battery health is unavailable or invalid")
            if minimum_soc is None:
                raise NoPlanError("Minimum cell voltage is unavailable or invalid")
            if solar is None or not pv_power_ready:
                raise NoPlanError("Solar input is unavailable or invalid")
            interval_days: int = self.settings["full_charge_interval_days"]
            if (
                not battery_power_ready
                and interval_days > 0
                and soc < 100
                and (
                    self.full_charge.last_full is None
                    or (now - self.full_charge.last_full).days >= interval_days
                )
            ):
                raise NoPlanError("Battery power is unavailable or invalid")
            plan = await self._async_plan(
                market.prices, now, capacity, soc, minimum_soc, load, solar, live_pv
            )
            if dt_util.utcnow() >= plan.steps[0].slot.end:
                raise NoPlanError("Plan's first price slot ended while planning")
        except (
            HomeAssistantError,
            KeyError,
            TypeError,
            ValueError,
            NoPlanError,
        ) as err:
            if self._boot_dispatch_pending and (
                self.data_or_none is None or self._activating
            ):
                _LOGGER.debug("Dispatch waiting for inputs: %s", err)
            else:
                self._boot_dispatch_pending = False
                if not self._dispatch_logged_unavailable:
                    self._dispatch_logged_unavailable = True
                    _LOGGER.warning("Dispatch unavailable: %s", err)
            return None
        self._boot_dispatch_pending = False
        if self._dispatch_logged_unavailable:
            self._dispatch_logged_unavailable = False
            _LOGGER.info("Dispatch recovered")
        return plan

    async def _async_market_snapshot(
        self,
        now: datetime,
        zone: tzinfo,
        workdays: Workdays,
        workdays_ready: bool,
    ) -> MarketSnapshot:
        if (
            async_sync_nordpool_issue(self.hass, self.config_entry)
            is not NordPoolSourceStatus.VALID
        ):
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="market_source_invalid"
            )
        try:
            market, updated_at = await self._market.async_prices(now)
        except (
            HomeAssistantError,
            TimeoutError,
            KeyError,
            TypeError,
            ValueError,
        ) as err:
            _LOGGER.debug("Could not update Nord Pool prices", exc_info=True)
            raise UpdateFailedUnreachable(
                translation_domain=DOMAIN, translation_key="market_update_failed"
            ) from err
        if not market or updated_at is None:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="market_prices_missing"
            )
        cache_key = (market, updated_at, workdays, workdays_ready, zone)
        if self._market_cache is not None and self._market_cache[0] == cache_key:
            return self._market_cache[1]
        settings = self.settings
        tariff = Tariff(
            settings["buy_fee"],
            settings["tax"],
            settings["day_transfer"],
            settings["night_transfer"],
            settings["vat_percent"],
            settings["sell_fee"],
        )
        intervals = price_intervals(market, zone, tariff, workdays)
        rows: list[dict[str, object]] = (
            [
                {
                    "t": price.start.astimezone(zone).isoformat(),
                    "p": round(price.before_vat, 5),
                    "r": round(price.spot, 5),
                }
                for price in intervals
            ]
            if workdays_ready
            else []
        )
        snapshot = MarketSnapshot(
            intervals, updated_at, rows, tariff_ready=workdays_ready
        )
        self._market_cache = (cache_key, snapshot)
        return snapshot

    @property
    def effective_minimum_soc(self) -> float | None:
        """Return the configured minimum raised by any latched low-cell floor."""
        if not self.full_charge.floor_ready:
            return None
        return max(float(self.settings["minimum_soc"]), self.full_charge.low_cell_floor)

    def _effective_capacity(self) -> float | None:
        capacity = number(self.settings["capacity"])
        if (entity_id := self.settings.get("battery_health")) is None:
            return capacity
        state = self.hass.states.get(entity_id)
        health = sensor_number(state)
        if (
            state is None
            or state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) != PERCENTAGE
            or health is None
            or not 0 < health <= 120
        ):
            return None
        return capacity * min(health, 100.0) / 100

    def _solar_forecast(self) -> SolarForecast | None:
        if not self._input_ready("pv_forecast"):
            return None
        samples: list[tuple[datetime, float]] = []
        if (entity_id := self.settings.get("pv_forecast")) and (
            state := self.hass.states.get(entity_id)
        ):
            forecast = state.attributes.get("forecast")
            if isinstance(forecast, (list, tuple)):
                for row in forecast:
                    if not isinstance(row, dict):
                        continue
                    try:
                        at = timestamp(row["datetime"])
                        kw = max(0.0, number(row["watts"]) / 1000)
                    except KeyError, TypeError, ValueError:
                        continue
                    samples.append((at, kw))
        return SolarForecast(samples, self.settings["inverter_kw"])

    def _battery(self, capacity: float, soc: float, minimum_soc: float) -> Battery:
        settings = self.settings
        return Battery(
            capacity=capacity,
            initial_soc=soc,
            minimum_soc=minimum_soc,
            terminal_soc=settings["terminal_soc"],
            inverter_kw=settings["inverter_kw"],
            charge_kw=settings["charge_kw"],
            absorption_kw=settings["absorption_kw"],
            import_kw=settings["import_kw"],
            export_kw=settings["export_kw"],
            charge_efficiency=settings["charge_efficiency"] / 100,
            discharge_efficiency=settings["discharge_efficiency"] / 100,
            wear=settings["wear"],
        )

    async def _async_plan(
        self,
        prices: tuple[PricedInterval, ...],
        now: datetime,
        capacity: float,
        soc: float,
        minimum_soc: float,
        load: PowerForecast,
        solar: SolarForecast,
        live_pv: float | None,
    ) -> Plan:
        deadline = self.full_charge.async_maintenance_deadline(
            now, self.settings["full_charge_interval_days"]
        )
        battery = replace(
            self._battery(capacity, soc, minimum_soc),
            maintenance_deadline=deadline,
            top_off_hours=self.full_charge.top_off_hours(now) if deadline else None,
        )
        slots = build_slots(prices, now, load, solar, live_pv_kw=live_pv)
        return await self.hass.async_add_executor_job(optimize, slots, battery)
