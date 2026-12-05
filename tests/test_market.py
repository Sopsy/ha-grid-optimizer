"""Test the persistent Nord Pool price cache with the Home Assistant store."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.json import JsonValueType

from custom_components.grid_optimizer.market import MarketPrices, price_store

NOW = datetime(2026, 12, 7, 22, tzinfo=UTC)
TODAY, TOMORROW, NEXT_DAY = "2026-12-07", "2026-12-08", "2026-12-09"
MIDNIGHT = NOW + timedelta(hours=1)


def _rows(day: str) -> list[JsonValueType]:
    start = datetime.fromisoformat(f"{day}T00:00:00+01:00")
    return [
        {
            "start": start.isoformat(),
            "end": (start + timedelta(days=1)).isoformat(),
            "price": -25,
        }
    ]


@pytest.mark.asyncio
async def test_restart_rollover_and_retry_for_unpublished_day(tmp_path):
    zone = await dt_util.async_get_time_zone("Europe/Oslo")
    calls = []
    published = {TODAY}

    async def prices(call: ServiceCall):
        day = call.data["date"]
        calls.append(day)
        if day == NEXT_DAY:
            raise HomeAssistantError("Nord Pool is offline")
        return {"FI": _rows(day) if day in published else []}

    def new_instance():
        hass = HomeAssistant(str(tmp_path))
        hass.services.async_register(
            "nordpool",
            "get_prices_for_date",
            prices,
            supports_response=SupportsResponse.ONLY,
        )
        return MarketPrices(hass, "optimizer", "nordpool", "FI", zone)

    first = new_instance()
    await first.async_load(NOW)
    original, updated_at = await first.async_prices(NOW)
    assert [p.spot for p in original] == [-0.025]
    assert updated_at == NOW
    assert calls == [TODAY, TOMORROW]

    # A new Home Assistant instance must read from disk, not an old coordinator.
    restarted = new_instance()
    at = NOW + timedelta(minutes=10)
    await restarted.async_load(at)
    assert await restarted.async_prices(at) == (original, NOW)
    assert calls == [TODAY, TOMORROW]

    published.add(TOMORROW)
    at = NOW + timedelta(minutes=30)
    both, updated_at = await restarted.async_prices(at)
    assert calls == [TODAY, TOMORROW, TOMORROW]
    assert both[:1] == original and both[1].start == MIDNIGHT
    assert updated_at == at

    assert await restarted.async_prices(MIDNIGHT) == (both[1:], at)
    assert calls == [TODAY, TOMORROW, TOMORROW, NEXT_DAY]
    after_rollover = new_instance()
    await after_rollover.async_load(MIDNIGHT)
    assert await after_rollover.async_prices(MIDNIGHT) == (both[1:], at)
    assert calls == [TODAY, TOMORROW, TOMORROW, NEXT_DAY]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "area", "bad_cache"),
    [
        ("other-entry", "FI", None),
        ("nordpool", "EE", None),
        ("nordpool", "FI", "invalid_timestamp"),
        ("nordpool", "FI", "empty_interval"),
        ("nordpool", "FI", "missing_update_time"),
    ],
)
async def test_unusable_cache_fetches_current_source(
    tmp_path: Path,
    source: str,
    area: str,
    bad_cache: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    hass = HomeAssistant(str(tmp_path))
    store = price_store(hass, "optimizer")
    start = "bad" if bad_cache == "invalid_timestamp" else NOW.isoformat()
    end = start if bad_cache == "empty_interval" else MIDNIGHT.isoformat()
    await store.async_save(
        {
            "source": "nordpool",
            "area": "FI",
            "days": {TODAY: [(start, end, 9)]},
            "updated_at": None
            if bad_cache == "missing_update_time"
            else NOW.isoformat(),
            "tomorrow_retry": None,
        }
    )
    calls = []

    async def prices(call: ServiceCall):
        assert call.data["config_entry"] == source
        assert call.data["areas"] == [area]
        day = call.data["date"]
        calls.append(day)
        return {area: _rows(day) if day == TODAY else []}

    hass.services.async_register(
        "nordpool",
        "get_prices_for_date",
        prices,
        supports_response=SupportsResponse.ONLY,
    )
    zone = await dt_util.async_get_time_zone("Europe/Oslo")
    market = MarketPrices(hass, "optimizer", source, area, zone)
    await market.async_load(NOW)
    rows, _ = await market.async_prices(NOW)
    assert [p.spot for p in rows] == [-0.025]
    assert calls == [TODAY, TOMORROW]
    assert ("Could not read cached Nord Pool prices" in caplog.text) == bool(bad_cache)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (None, TypeError),
        ([0], TypeError),
        ([{"start": 0, "end": MIDNIGHT.isoformat(), "price": 10}], ValueError),
        (
            [{"start": MIDNIGHT.isoformat(), "end": NOW.isoformat(), "price": 10}],
            ValueError,
        ),
    ],
)
async def test_invalid_current_day_is_not_cached(
    tmp_path: Path, payload: JsonValueType, error: type[Exception]
) -> None:
    hass = HomeAssistant(str(tmp_path))
    calls = []

    async def prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        calls.append(day)
        if len(calls) == 1:
            return {"FI": payload}
        return {"FI": _rows(day) if day == TODAY else []}

    hass.services.async_register(
        "nordpool",
        "get_prices_for_date",
        prices,
        supports_response=SupportsResponse.ONLY,
    )
    zone = await dt_util.async_get_time_zone("Europe/Oslo")
    assert zone is not None
    market = MarketPrices(hass, "optimizer", "nordpool", "FI", zone)

    with pytest.raises(error):
        await market.async_prices(NOW)
    assert calls == [TODAY]
    assert await price_store(hass, "optimizer").async_load() is None

    rows, updated_at = await market.async_prices(NOW)
    assert [p.spot for p in rows] == [-0.025]
    assert updated_at == NOW
    assert calls == [TODAY, TODAY, TOMORROW]
