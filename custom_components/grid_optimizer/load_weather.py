"""Read Home Assistant weather inputs for the household load model."""

import asyncio
import logging
from bisect import bisect_right
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from math import isfinite, radians, sin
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


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except OverflowError, ValueError:
        return None
    return result if isfinite(result) else None


def _temperature(value: object, unit: object) -> float | None:
    temperature = _number(value)
    if temperature is None or not isinstance(unit, str):
        return None
    if unit not in TemperatureConverter.VALID_UNITS:
        return None
    celsius = TemperatureConverter.convert(temperature, unit, UnitOfTemperature.CELSIUS)
    return celsius if -100 <= celsius <= 75 else None


def irradiance_wm2(state: State | None) -> float | None:
    """Read instantaneous solar irradiance in W/m²."""
    if state is None or state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) not in (
        UnitOfIrradiance.WATTS_PER_SQUARE_METER,
        "W/m2",
    ):
        return None
    value = _number(state.state)
    return value if value is not None and 0 <= value <= 2000 else None


def _clear_fraction(cloud: object, condition: object) -> float | None:
    coverage = _number(cloud)
    if coverage is not None and 0 <= coverage <= 100:
        return 1.0 - coverage / 100.0
    return (
        _CONDITION_CLEAR_FRACTION.get(condition) if isinstance(condition, str) else None
    )


def _row_start(value: object) -> datetime | None:
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value.astimezone(UTC)
    except OverflowError, ValueError:
        pass
    return None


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
        self._hourly: list[tuple[datetime, float | None, float | None]] = []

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
        state = self._state()
        if state is None:
            self._hourly = []
            self._attempted_at = None
            return
        if (
            self._attempted_at is not None
            and timedelta() <= now - self._attempted_at < _FORECAST_TTL
        ):
            return

        self._attempted_at = now
        self._hourly = []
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
            ):
                continue
            temperature = _temperature(row.get("temperature"), unit)
            clear = _clear_fraction(row.get("cloud_coverage"), row.get("condition"))
            if temperature is not None or clear is not None:
                hourly[start] = temperature, clear
        self._hourly = [(start, *hourly[start]) for start in sorted(hourly)]

    def current(self, at: datetime) -> WeatherContext:
        """Prefer measured temperature, with a forecast fallback for this time."""
        temperature, sun = self._current(at)
        return temperature, self._adjust_sun(sun)

    def observed(
        self, at: datetime, irradiance: float | None, pv_kw: float | None
    ) -> WeatherContext:
        """Use a completed quarter of local sunshine and update the site calibration."""
        temperature, proxy = self._current(at)
        sun = self._adjust_sun(proxy)
        w_xx, w_xy, pv_xx, pv_xy = self.calibration
        measured = None if irradiance is None else min(1.0, irradiance / 1000)
        estimate = sun
        if measured is not None:
            estimate = measured
        elif pv_kw is not None and pv_xx >= 0.2 and pv_xy > 0:
            estimate = min(1.0, pv_kw * (pv_xx / pv_xy))

        # Fit weather proxy -> irradiance, and sunshine -> PV kW, through zero.
        if measured is not None and proxy is not None and proxy >= 0.1:
            w_xx = _SUN_DECAY * w_xx + proxy**2
            w_xy = _SUN_DECAY * w_xy + proxy * measured
        reference = measured if measured is not None else sun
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

    def _adjust_sun(self, proxy: float | None) -> float | None:
        xx, xy, _, _ = self.calibration
        if proxy is None or xx < 0.2:
            return proxy
        return min(1.0, proxy * min(2.0, max(0.25, xy / xx)))

    def _current(self, at: datetime) -> WeatherContext:
        temperature = None
        if self._temperature_id and (
            sensor := self._hass.states.get(self._temperature_id)
        ):
            temperature = _temperature(
                sensor.state, sensor.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
            )
        forecast_temperature, forecast_sun = self._forecast(at)
        if temperature is None:
            temperature = forecast_temperature
        if (state := self._state()) is None:
            return self._context(at, temperature, None)
        attrs = state.attributes
        if temperature is None:
            temperature = _temperature(
                attrs.get("temperature"), attrs.get("temperature_unit")
            )
        temperature, sun = self._context(
            at, temperature, _clear_fraction(attrs.get("cloud_coverage"), state.state)
        )
        return temperature, sun if sun is not None else forecast_sun

    def forecast(self, at: datetime) -> WeatherContext:
        """Return the cached row covering the aware timestamp, without filling gaps."""
        temperature, sun = self._forecast(at)
        return temperature, self._adjust_sun(sun)

    def _forecast(self, at: datetime) -> WeatherContext:
        at = at.astimezone(UTC)
        index = bisect_right(self._hourly, at, key=lambda row: row[0]) - 1
        if index < 0 or self._now is None:
            return _MISSING
        start, temperature, clear = self._hourly[index]
        if max(at, self._now) - start >= _HOUR:
            return _MISSING
        return self._context(at, temperature, clear)

    def _context(
        self, at: datetime, temperature: float | None, clear: float | None
    ) -> WeatherContext:
        if temperature is None and clear is None:
            return _MISSING
        # Use the same apparent (refraction-corrected) elevation as HA's Sun entity.
        angle = cast(
            "float", elevation(get_astral_observer(self._hass), at.astimezone(UTC))
        )
        if angle <= 0:
            return temperature, 0.0
        return temperature, None if clear is None else clear * sin(radians(angle))
