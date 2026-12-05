"""Read Home Assistant weather inputs for the household load model."""

import asyncio
import logging
from bisect import bisect_right
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from math import radians, sin
from typing import cast

from astral.sun import elevation  # type: ignore[import-untyped]
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    UnitOfIrradiance,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.sun import get_astral_observer
from homeassistant.util.unit_conversion import TemperatureConverter

from .forecast import optional_number, timestamp
from .load import quarter_start

type WeatherContext = tuple[float | None, float | None]
type SunCalibration = tuple[float, float, float, float]

_LOGGER = logging.getLogger(__name__)
_FORECAST_TTL = timedelta(minutes=30)
_FORECAST_TIMEOUT = 3
_HOUR = timedelta(hours=1)
_MISSING = (None, None)
_SUN_DECAY = 0.98
_CONDITION_CLEAR_FRACTION = {
    "sunny": 1.0,
    "clear-night": 1.0,
    "windy": 0.8,
    "windy-variant": 0.5,
    "partlycloudy": 0.5,
    "cloudy": 0.2,
    "fog": 0.1,
    "rainy": 0.1,
    "snowy": 0.1,
    "snowy-rainy": 0.1,
    "pouring": 0.0,
    "hail": 0.0,
    "lightning": 0.0,
    "lightning-rainy": 0.0,
}


def _temperature(value: object, unit: object) -> float | None:
    temperature = optional_number(value)
    if temperature is None or not isinstance(unit, str):
        return None
    if unit not in TemperatureConverter.VALID_UNITS:
        return None
    celsius = TemperatureConverter.convert(temperature, unit, UnitOfTemperature.CELSIUS)
    return celsius if -100 <= celsius <= 75 else None


def temperature_celsius(state: State | None) -> float | None:
    """Read the outdoor temperature sensor in Celsius."""
    if state is None:
        return None
    return _temperature(state.state, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))


def irradiance_wm2(state: State | None) -> float | None:
    """Read instantaneous solar irradiance in W/m²."""
    if state is None or state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) not in (
        UnitOfIrradiance.WATTS_PER_SQUARE_METER,
        "W/m2",
    ):
        return None
    value = optional_number(state.state)
    return value if value is not None and 0 <= value <= 2000 else None


def _clear_fraction(cloud: object, condition: object) -> float | None:
    coverage = optional_number(cloud)
    if coverage is not None and 0 <= coverage <= 100:
        return 1.0 - coverage / 100.0
    return (
        _CONDITION_CLEAR_FRACTION.get(condition) if isinstance(condition, str) else None
    )


def _row_start(value: object) -> datetime | None:
    try:
        return timestamp(value)
    except ValueError:
        return None


def _adjust_sun(calibration: SunCalibration, proxy: float | None) -> float | None:
    xx, xy, _, _ = calibration
    if proxy is None or xx < 0.2:
        return proxy
    return min(1.0, proxy * min(2.0, max(0.25, xy / xx)))


def _context(
    observer: object,
    at: datetime,
    temperature: float | None,
    clear: float | None,
) -> WeatherContext:
    if temperature is None and clear is None:
        return _MISSING
    # Use the same apparent (refraction-corrected) elevation as HA's Sun entity.
    angle = cast("float", elevation(observer, at.astimezone(UTC)))
    if angle <= 0:
        return temperature, 0.0
    return temperature, None if clear is None else clear * sin(radians(angle))


def _resolve_current(
    readings: tuple[float | None, bool, float | None, float | None],
    forecast_context: WeatherContext,
    observer: object,
    at: datetime,
) -> WeatherContext:
    measured_temp, has_weather, weather_temp, weather_clear = readings
    forecast_temp, forecast_clear = forecast_context
    temperature = measured_temp if measured_temp is not None else forecast_temp
    if not has_weather:
        return _context(observer, at, temperature, None)
    if temperature is None:
        temperature = weather_temp
    clear = forecast_clear if weather_clear is None else weather_clear
    return _context(observer, at, temperature, clear)


def _hourly_row(
    hourly: list[tuple[datetime, WeatherContext]],
    cached_now: datetime | None,
    at: datetime,
) -> WeatherContext:
    index = bisect_right(hourly, at, key=lambda row: row[0]) - 1
    if index < 0 or cached_now is None:
        return _MISSING
    start, context = hourly[index]
    return context if max(at, cached_now) - start < _HOUR else _MISSING


class LoadWeather:
    """Read outdoor temperature and a sunshine proxy from optional inputs."""

    def __init__(
        self,
        hass: HomeAssistant,
        entity_id: str | None,
        temperature_id: str | None = None,
        calibration: SunCalibration = (0, 0, 0, 0),
    ) -> None:
        self._hass = hass
        self._entity_id = entity_id
        self._temperature_id = temperature_id
        self.calibration = calibration
        self._now: datetime | None = None
        self._attempted_at: datetime | None = None
        self._hourly: list[tuple[datetime, WeatherContext]] = []

    def _state(self) -> State | None:
        if self._entity_id is None:
            return None
        state = self._hass.states.get(self._entity_id)
        return state if state is not None and state.state != STATE_UNAVAILABLE else None

    async def async_refresh(self, now: datetime) -> None:
        """Refresh the cached hourly forecast at most every 30 minutes."""
        if (entity_id := self._entity_id) is None:
            return
        self._now = now = now.astimezone(UTC)
        self._hourly = [row for row in self._hourly if now - row[0] < _HOUR]
        state = self._state()
        if state is None:
            self._attempted_at = None
            return
        if (
            self._attempted_at is not None
            and timedelta() <= now - self._attempted_at < _FORECAST_TTL
        ):
            return

        self._attempted_at = now
        try:
            async with asyncio.timeout(_FORECAST_TIMEOUT):
                response = await self._hass.services.async_call(
                    "weather",
                    "get_forecasts",
                    {"type": "hourly"},
                    target={"entity_id": entity_id},
                    blocking=True,
                    return_response=True,
                )
        except Exception:
            _LOGGER.debug(
                "Could not get hourly forecast for %s", entity_id, exc_info=True
            )
            return

        entity = response.get(entity_id) if isinstance(response, Mapping) else None
        rows = entity.get("forecast") if isinstance(entity, Mapping) else None
        if not isinstance(rows, list):
            return

        unit = state.attributes.get("temperature_unit")
        hourly: dict[datetime, WeatherContext] = {}
        for row in rows:
            if (
                not isinstance(row, Mapping)
                or (start := _row_start(row.get("datetime"))) is None
                or now - start >= _HOUR
            ):
                continue
            temperature = _temperature(row.get("temperature"), unit)
            clear = _clear_fraction(row.get("cloud_coverage"), row.get("condition"))
            if temperature is not None or clear is not None:
                hourly[start] = temperature, clear
        self._hourly = sorted(hourly.items())

    def observed(
        self, at: datetime, irradiance: float | None, pv_kw: float | None
    ) -> WeatherContext:
        """Use a completed quarter of local sunshine and update the site calibration."""
        at_utc = at.astimezone(UTC)
        temperature, proxy = _resolve_current(
            self._live_readings(),
            _hourly_row(self._hourly, self._now, at_utc),
            get_astral_observer(self._hass),
            at_utc,
        )
        sun = _adjust_sun(self.calibration, proxy)
        w_xx, w_xy, pv_xx, pv_xy = self.calibration
        measured = None if irradiance is None else min(1.0, irradiance / 1000)
        reference = measured if measured is not None else sun
        estimate = reference
        if measured is None and pv_kw is not None and pv_xx >= 0.2 and pv_xy > 0:
            estimate = min(1.0, pv_kw * (pv_xx / pv_xy))

        # Fit weather proxy -> irradiance, and sunshine -> PV kW, through zero.
        if measured is not None and proxy is not None and proxy >= 0.1:
            w_xx = _SUN_DECAY * w_xx + proxy**2
            w_xy = _SUN_DECAY * w_xy + proxy * measured
        if (
            reference is not None
            and reference >= 0.1
            and pv_kw is not None
            and pv_kw >= 0.05
        ):
            pv_xx = _SUN_DECAY * pv_xx + reference**2
            pv_xy = _SUN_DECAY * pv_xy + reference * pv_kw
        self.calibration = w_xx, w_xy, pv_xx, pv_xy
        return temperature, estimate

    def _live_readings(
        self,
    ) -> tuple[float | None, bool, float | None, float | None]:
        measured_temp = (
            temperature_celsius(self._hass.states.get(self._temperature_id))
            if self._temperature_id
            else None
        )
        if (state := self._state()) is None:
            return measured_temp, False, None, None
        attrs = state.attributes
        return (
            measured_temp,
            True,
            _temperature(attrs.get("temperature"), attrs.get("temperature_unit")),
            _clear_fraction(attrs.get("cloud_coverage"), state.state),
        )

    def weather_at(self, now: datetime) -> Callable[[datetime], WeatherContext]:
        """Capture event-loop state so horizon sun elevations run in the executor."""
        observer = get_astral_observer(self._hass)
        readings = self._live_readings()
        hourly = self._hourly
        cached_now = self._now
        calibration = self.calibration
        current_quarter = quarter_start(now.astimezone(UTC))

        def lookup(at: datetime) -> WeatherContext:
            at_utc = at.astimezone(UTC)
            row = _hourly_row(hourly, cached_now, at_utc)
            temp, sun = (
                _resolve_current(readings, row, observer, at_utc)
                if quarter_start(at_utc) == current_quarter
                else _context(observer, at_utc, *row)
            )
            return temp, _adjust_sun(calibration, sun)

        return lookup
