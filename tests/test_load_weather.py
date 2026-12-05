"""Exercise the weather adapter with Home Assistant states and service responses."""

from asyncio import Event, wait_for
from datetime import UTC, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature
from homeassistant.core import HomeAssistant, ServiceCall, State, SupportsResponse

from custom_components.grid_optimizer import load_weather
from custom_components.grid_optimizer.load_weather import LoadWeather, irradiance_wm2

ENTITY_ID = "weather.home"
OUTDOOR = "sensor.outdoor_temperature"
NOON = datetime(2026, 3, 20, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)
MISSING = (None, None)


@pytest_asyncio.fixture
async def hass(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.config.latitude = 0.0
    hass.config.longitude = 0.0
    return hass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unit", "measured", "predicted"),
    [
        (UnitOfTemperature.CELSIUS, 20, 10),
        (UnitOfTemperature.FAHRENHEIT, 68, "50"),
        (UnitOfTemperature.KELVIN, 293.15, 283.15),
    ],
)
async def test_converts_observed_and_forecast_temperature(
    hass, unit, measured, predicted
):
    hass.states.async_set(
        ENTITY_ID, "sunny", {"temperature": measured, "temperature_unit": unit}
    )

    async def get_forecasts(call: ServiceCall):
        assert call.data == {"type": "hourly", "entity_id": ENTITY_ID}
        return {
            ENTITY_ID: {
                "forecast": [
                    {
                        "datetime": NOON.isoformat(),
                        "temperature": predicted,
                        "condition": "sunny",
                    }
                ]
            }
        }

    hass.services.async_register(
        "weather",
        "get_forecasts",
        get_forecasts,
        supports_response=SupportsResponse.ONLY,
    )
    weather = LoadWeather(hass, ENTITY_ID, OUTDOOR)
    assert weather.current(NOON)[0] == pytest.approx(20.0)
    assert weather.forecast(NOON) == MISSING
    await weather.async_refresh(NOON)
    assert weather.forecast(NOON)[0] == pytest.approx(10.0)
    assert weather.current(NOON)[0] == pytest.approx(10.0)
    assert weather.forecast(NOON)[1] == weather.current(NOON)[1]

    hass.states.async_set(
        OUTDOOR, "32", {"unit_of_measurement": UnitOfTemperature.FAHRENHEIT}
    )
    assert weather.current(NOON)[0] == 0
    assert weather.forecast(NOON)[0] == pytest.approx(10.0)
    assert weather.forecast(NOON + HOUR) == MISSING

    for state, bad_unit in (
        (STATE_UNAVAILABLE, UnitOfTemperature.CELSIUS),
        ("nan", UnitOfTemperature.CELSIUS),
        ("5", "W"),
    ):
        hass.states.async_set(OUTDOOR, state, {"unit_of_measurement": bad_unit})
        assert weather.current(NOON)[0] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_sunshine_uses_home_solar_elevation_and_cloud_first(hass):
    weather = LoadWeather(hass, ENTITY_ID)
    attrs = {"temperature": 21, "temperature_unit": UnitOfTemperature.CELSIUS}

    assert weather.current(NOON) == MISSING
    hass.states.async_set(ENTITY_ID, "sunny", attrs)
    temperature, clear = weather.current(NOON)
    assert temperature == 21
    assert 0.95 < clear <= 1.0
    assert 0 < weather.current(NOON - 4 * HOUR)[1] < clear
    assert weather.current(NOON - 12 * HOUR) == (21, 0.0)

    hass.states.async_set(ENTITY_ID, "partlycloudy", attrs)
    assert weather.current(NOON)[1] == pytest.approx(clear * 0.5)
    hass.states.async_set(ENTITY_ID, "sunny", {**attrs, "cloud_coverage": 75})
    assert weather.current(NOON)[1] == pytest.approx(clear * 0.25)
    hass.config.longitude = 180
    assert weather.current(NOON) == (21, 0.0)

    hass.states.async_set(ENTITY_ID, STATE_UNAVAILABLE, attrs)
    assert weather.current(NOON) == MISSING
    hass.config.longitude = 0
    hass.states.async_set(ENTITY_ID, STATE_UNKNOWN, attrs)
    assert weather.current(NOON) == (21, None)
    hass.states.async_set(ENTITY_ID, "sunny", {**attrs, "temperature_unit": "invalid"})
    assert weather.current(NOON) == (None, clear)


@pytest.mark.asyncio
async def test_local_sunshine_preference_and_forecast_calibration(hass):
    hass.states.async_set(
        ENTITY_ID, "sunny", {"temperature": 10, "temperature_unit": "°C"}
    )

    async def get_forecasts(_call: ServiceCall):
        return {
            ENTITY_ID: {
                "forecast": [
                    {
                        "datetime": (NOON + HOUR).isoformat(),
                        "temperature": 12,
                        "condition": "sunny",
                    }
                ]
            }
        }

    hass.services.async_register(
        "weather",
        "get_forecasts",
        get_forecasts,
        supports_response=SupportsResponse.ONLY,
    )
    weather = LoadWeather(hass, ENTITY_ID)
    await weather.async_refresh(NOON)
    future = NOON + HOUR
    raw_forecast = weather.forecast(future)[1]
    temp, clear = weather.current(NOON)
    assert weather.observed(NOON, None, 5 * clear) == (temp, clear)
    for quarter in range(12):
        at = NOON - timedelta(minutes=15 * (11 - quarter))
        assert weather.observed(at, 600, 3) == (10, 0.6)

    assert weather.observed(NOON, None, 1.5)[1] == pytest.approx(0.3)
    assert weather.observed(NOON, 0, 3) == (10, 0)
    assert weather.observed(NOON, None, 0) == (10, 0)
    assert weather.observed(NOON, None, None) == weather.current(NOON)
    assert weather.forecast(future)[0] == 12
    assert 0.4 < weather.forecast(future)[1] < raw_forecast
    reloaded = LoadWeather(hass, ENTITY_ID, calibration=weather.calibration)
    assert reloaded.current(NOON) == weather.current(NOON)


@pytest.mark.asyncio
async def test_pv_calibrates_without_irradiance(hass):
    hass.states.async_set(
        ENTITY_ID, "sunny", {"temperature": 10, "temperature_unit": "°C"}
    )
    weather = LoadWeather(hass, ENTITY_ID)
    for hour in (9, 10, 11):
        at = NOON.replace(hour=hour)
        _, sun = weather.current(at)
        weather.observed(at, None, 2 * sun)
    assert weather.observed(NOON, None, 1) == pytest.approx((10, 0.5))
    assert weather.observed(NOON, None, None) == weather.current(NOON)


def test_irradiance_requires_a_valid_power_density():
    assert irradiance_wm2(None) is None
    for value, unit, expected in (
        ("0", "W/m²", 0),
        ("650", "W/m2", 650),
        ("650", "W", None),
        ("unavailable", "W/m²", None),
        ("NaN", "W/m²", None),
        ("-1", "W/m²", None),
        ("6500", "W/m²", None),
    ):
        assert (
            irradiance_wm2(State("sensor.sun", value, {"unit_of_measurement": unit}))
            == expected
        )


@pytest.mark.asyncio
async def test_forecast_only_covers_valid_hourly_rows(hass):
    hass.states.async_set(
        ENTITY_ID,
        "sunny",
        {"temperature": 20, "temperature_unit": UnitOfTemperature.CELSIUS},
    )
    first = NOON + timedelta(minutes=15)
    last = first + 3 * HOUR
    night = NOON + 12 * HOUR

    async def get_forecasts(_call):
        return {
            "weather.other": {
                "forecast": [{"datetime": NOON.isoformat(), "temperature": 99}]
            },
            ENTITY_ID: {
                "forecast": [
                    {"datetime": last, "temperature": "nan", "condition": "cloudy"},
                    {"datetime": night.isoformat(), "temperature": 7},
                    {"datetime": (NOON - 2 * HOUR).isoformat(), "temperature": 19},
                    None,
                    {"datetime": ["not", "a", "timestamp"], "temperature": 99},
                    {"datetime": "bad timestamp", "temperature": 99},
                    {
                        "datetime": NOON.replace(tzinfo=None).isoformat(),
                        "temperature": 99,
                    },
                    {
                        "datetime": (first + HOUR).isoformat(),
                        "temperature": True,
                        "condition": [],
                    },
                    {
                        "datetime": first.astimezone(
                            timezone(timedelta(hours=5, minutes=30))
                        ).isoformat(),
                        "temperature": 18,
                        "cloud_coverage": 25,
                        "condition": "cloudy",
                    },
                ]
            },
        }

    hass.services.async_register(
        "weather",
        "get_forecasts",
        get_forecasts,
        supports_response=SupportsResponse.ONLY,
    )
    weather = LoadWeather(hass, ENTITY_ID)
    await weather.async_refresh(NOON)
    assert weather.forecast(NOON - 2 * HOUR) == MISSING
    assert weather.forecast(NOON) == MISSING
    at = first + timedelta(minutes=45)
    assert weather.forecast(at) == pytest.approx((18, weather.current(at)[1] * 0.75))
    assert weather.forecast(first + HOUR) == MISSING
    assert weather.forecast(first + 2 * HOUR) == MISSING
    temperature, sun = weather.forecast(last)
    assert temperature is None
    assert sun == pytest.approx(weather.current(last)[1] * 0.2)
    assert weather.forecast(night) == (7, 0.0)
    assert weather.forecast(night + HOUR) == MISSING


@pytest.mark.asyncio
async def test_forecast_cache_expires_and_discards_data_on_failure(hass):
    hass.states.async_set(
        ENTITY_ID, "sunny", {"temperature_unit": UnitOfTemperature.CELSIUS}
    )
    calls = 0

    async def get_forecasts(_call):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("provider failed")
        if calls == 3:
            return {ENTITY_ID: {"forecast": "invalid"}}
        return {
            ENTITY_ID: {"forecast": [{"datetime": NOON.isoformat(), "temperature": 14}]}
        }

    hass.services.async_register(
        "weather",
        "get_forecasts",
        get_forecasts,
        supports_response=SupportsResponse.ONLY,
    )
    weather = LoadWeather(hass, ENTITY_ID)
    await weather.async_refresh(NOON)
    cached_at = NOON + timedelta(minutes=29)
    await weather.async_refresh(cached_at)
    assert calls == 1
    assert weather.forecast(cached_at) == (14, None)

    retry_at = NOON + timedelta(minutes=30)
    await weather.async_refresh(retry_at)
    assert calls == 2
    assert weather.forecast(retry_at) == MISSING
    assert weather.current(retry_at)[1] > 0
    await weather.async_refresh(retry_at + timedelta(minutes=1))
    assert calls == 2
    await weather.async_refresh(NOON + HOUR)
    assert calls == 3
    assert weather.forecast(NOON + HOUR) == MISSING


@pytest.mark.asyncio
async def test_missing_entity_or_service_is_nonfatal(hass):
    weather = LoadWeather(hass, ENTITY_ID)
    await weather.async_refresh(NOON)
    assert weather.current(NOON) == weather.forecast(NOON) == MISSING

    hass.states.async_set(
        ENTITY_ID, "sunny", {"temperature_unit": UnitOfTemperature.CELSIUS}
    )
    await weather.async_refresh(NOON)
    assert weather.current(NOON)[1] > 0
    assert weather.forecast(NOON) == MISSING


@pytest.mark.asyncio
async def test_sensor_temperature_works_without_a_weather_entity(
    hass: HomeAssistant,
) -> None:
    weather = LoadWeather(hass, None, OUTDOOR)
    hass.states.async_set(
        OUTDOOR, "50", {"unit_of_measurement": UnitOfTemperature.FAHRENHEIT}
    )
    await weather.async_refresh(NOON)
    assert weather.current(NOON) == (10, None)
    assert weather.forecast(NOON) == MISSING

    hass.states.async_set(
        OUTDOOR, "76", {"unit_of_measurement": UnitOfTemperature.CELSIUS}
    )
    assert weather.current(NOON) == MISSING


@pytest.mark.asyncio
async def test_stalled_forecast_falls_back_without_waiting_for_provider(
    hass, monkeypatch
):
    monkeypatch.setattr(load_weather, "_FORECAST_TIMEOUT", 0.01)
    hass.states.async_set(
        ENTITY_ID,
        "cloudy",
        {"temperature": 12, "temperature_unit": UnitOfTemperature.CELSIUS},
    )
    release = Event()

    async def get_forecasts(_call):
        await release.wait()
        return {ENTITY_ID: {"forecast": []}}

    hass.services.async_register(
        "weather",
        "get_forecasts",
        get_forecasts,
        supports_response=SupportsResponse.ONLY,
    )
    weather = LoadWeather(hass, ENTITY_ID)
    try:
        await wait_for(weather.async_refresh(NOON), 1)
    finally:
        release.set()
    await hass.async_block_till_done()
    assert weather.current(NOON)[0] == 12
    assert weather.forecast(NOON) == MISSING
