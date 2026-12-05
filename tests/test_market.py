"""Test the persistent Nord Pool price cache with the Home Assistant store."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from aiohttp import ClientError
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.json import JsonValueType

from custom_components.grid_optimizer.market import MarketPrices
from custom_components.grid_optimizer.storage import entry_store
from tests.common import ENTRY_ID, async_add_entry, config_entry

NOW = datetime(2026, 12, 7, 22, tzinfo=UTC)
TODAY, TOMORROW, NEXT_DAY = "2026-12-07", "2026-12-08", "2026-12-09"
MIDNIGHT = NOW + timedelta(hours=1)
OSLO = ZoneInfo("Europe/Oslo")
SOURCE = "nordpool"
AREA = "FI"


async def _market(
    hass: HomeAssistant,
    prices: Callable[[ServiceCall], Awaitable[ServiceResponse]],
    area: str = AREA,
) -> MarketPrices:
    """Add a Nord Pool entry for the area with its price service."""
    hass.config_entries = ConfigEntries(hass, {})
    await async_add_entry(
        hass, config_entry({"areas": [area]}, domain="nordpool", entry_id=SOURCE)
    )
    hass.services.async_register(
        "nordpool",
        "get_prices_for_date",
        prices,
        supports_response=SupportsResponse.ONLY,
    )
    return MarketPrices(hass, ENTRY_ID, area, OSLO)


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
@pytest.mark.parametrize(("day", "quarters"), [("2026-03-29", 92), ("2026-10-25", 100)])
async def test_gap_is_retried_after_delay_and_complete_dst_day_survives_restart(
    tmp_path: Path, day: str, quarters: int
) -> None:
    local_start = datetime.fromisoformat(day).replace(tzinfo=OSLO)
    start = local_start.astimezone(UTC)
    end = (local_start + timedelta(days=1)).astimezone(UTC)
    quarter = timedelta(minutes=15)
    assert (end - start) / quarter == quarters
    rows = [
        {
            "start": (start + i * quarter).isoformat(),
            "end": (start + (i + 1) * quarter).isoformat(),
            "price": 10,
        }
        for i in range(quarters)
    ]
    calls: list[str] = []
    complete = False

    async def prices(call: ServiceCall) -> ServiceResponse:
        date = call.data["date"]
        calls.append(date)
        if date != day:
            return {AREA: []}
        return {AREA: rows[::-1] + rows[:1] if complete else rows[:7] + rows[8:]}

    market = await _market(HomeAssistant(str(tmp_path)), prices)
    partial, _ = await market.async_prices(start)
    assert len(partial) == quarters - 1
    assert (await market.async_prices(start + quarter))[0] == partial
    assert calls.count(day) == 1

    complete = True
    at = start + 2 * quarter
    restored, updated_at = await market.async_prices(at)
    assert len(restored) == quarters
    assert restored[7].start == start + 7 * quarter
    assert updated_at == at
    assert calls.count(day) == 2

    reloaded = await _market(HomeAssistant(str(tmp_path)), prices)
    await reloaded.async_load(at + quarter)
    assert await reloaded.async_prices(at + quarter) == (restored, at)
    assert calls.count(day) == 2


@pytest.mark.asyncio
async def test_conflicting_prices_are_not_deduplicated(tmp_path: Path) -> None:
    row = _rows(TODAY)[0]
    assert isinstance(row, dict)
    calls = []

    async def prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        calls.append(day)
        return {AREA: [row, {**row, "price": 10}, row] if day == TODAY else []}

    market = await _market(HomeAssistant(str(tmp_path)), prices)
    rows, _ = await market.async_prices(NOW)
    assert [p.spot for p in rows] == [-0.025, 0.01]
    assert (await market.async_prices(NOW + timedelta(minutes=30)))[0] == rows
    assert calls.count(TODAY) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [HomeAssistantError("Nord Pool is offline"), ClientError("Offline")]
)
async def test_restart_rollover_and_retry_for_unpublished_day(
    tmp_path: Path, error: Exception
) -> None:
    calls: list[str] = []
    published = {TODAY}

    async def prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        calls.append(day)
        if day == NEXT_DAY:
            raise error
        return {AREA: _rows(day) if day in published else []}

    async def new_instance() -> MarketPrices:
        return await _market(HomeAssistant(str(tmp_path)), prices)

    first = await new_instance()
    await first.async_load(NOW)
    original, updated_at = await first.async_prices(NOW)
    assert [p.spot for p in original] == [-0.025]
    assert updated_at == NOW
    assert calls == [TODAY, TOMORROW]
    assert await first.async_prices(NOW + timedelta(minutes=10)) == (original, NOW)
    assert calls == [TODAY, TOMORROW]

    # Reloading reads today's complete cache from disk and retries tomorrow immediately.
    published.add(TOMORROW)
    restarted = await new_instance()
    at = NOW + timedelta(minutes=10)
    await restarted.async_load(at)
    both, updated_at = await restarted.async_prices(at)
    assert calls == [TODAY, TOMORROW, TOMORROW]
    assert both[:1] == original and both[1].start == MIDNIGHT
    assert updated_at == at

    # Midnight Oslo is 00:00 (before 12:55 Oslo), so NEXT_DAY is not polled yet.
    assert await restarted.async_prices(MIDNIGHT) == (both[1:], at)
    assert calls == [TODAY, TOMORROW, TOMORROW]
    # Afternoon: NEXT_DAY is polled and fails, while TOMORROW (now today) stays cached.
    assert await restarted.async_prices(MIDNIGHT + timedelta(hours=13)) == (
        both[1:],
        at,
    )
    assert calls == [TODAY, TOMORROW, TOMORROW, NEXT_DAY]
    after_rollover = await new_instance()
    await after_rollover.async_load(MIDNIGHT)
    assert await after_rollover.async_prices(MIDNIGHT) == (both[1:], at)
    assert calls == [TODAY, TOMORROW, TOMORROW, NEXT_DAY]


@pytest.mark.asyncio
async def test_tomorrow_schedule_starts_at_1355_finnish_time_with_fast_retries(
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    today, tomorrow = TOMORROW, NEXT_DAY
    publish_time = datetime(2026, 12, 8, 12, 10, tzinfo=UTC)  # 14:10 FI / 13:10 Oslo
    now = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)  # 08:00 FI / 07:00 Oslo

    async def prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        calls.append(day)
        if day == today:
            return {AREA: _rows(day)}
        return {AREA: _rows(day) if now >= publish_time else []}

    hass = HomeAssistant(str(tmp_path))
    market = await _market(hass, prices)
    await market.async_load(now)

    # Morning through 13:50 FI (12:50 Oslo): tomorrow is not polled.
    today_only, _ = await market.async_prices(now)
    assert len(today_only) == 1
    now = datetime(2026, 12, 8, 11, 50, tzinfo=UTC)
    await market.async_prices(now)
    assert calls == [today]

    # 13:55 FI (12:55 Oslo) through 14:10 FI: retries every 5 minutes until published.
    for minutes in (5, 10, 15, 20):
        now = datetime(2026, 12, 8, 11, 50, tzinfo=UTC) + timedelta(minutes=minutes)
        await market.async_prices(now)
    assert calls == [today, tomorrow, tomorrow, tomorrow, tomorrow]

    # After 14:25 FI (13:25 Oslo), unpublished tomorrow falls back to 30-minute retries.
    publish_time = datetime(2026, 12, 8, 18, 0, tzinfo=UTC)
    late = MarketPrices(hass, "late", AREA, OSLO)
    now = datetime(2026, 12, 8, 12, 25, tzinfo=UTC)  # 14:25 FI / 13:25 Oslo
    calls.clear()
    await late.async_prices(now)
    assert calls == [today, tomorrow]
    now += timedelta(minutes=5)
    await late.async_prices(now)
    assert len(calls) == 2
    now += timedelta(minutes=25)
    await late.async_prices(now)
    assert calls == [today, tomorrow, tomorrow]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("area", "bad_cache"),
    [
        ("EE", None),
        (AREA, "invalid_timestamp"),
        (AREA, "empty_interval"),
        (AREA, "missing_update_time"),
    ],
)
async def test_unusable_cache_fetches_current_area(
    tmp_path: Path,
    area: str,
    bad_cache: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    hass = HomeAssistant(str(tmp_path))
    store = entry_store(hass, ENTRY_ID, "prices")
    start = "bad" if bad_cache == "invalid_timestamp" else NOW.isoformat()
    end = start if bad_cache == "empty_interval" else MIDNIGHT.isoformat()
    await store.async_save(
        {
            "area": AREA,
            "days": {TODAY: [(start, end, 9)]},
            "updated_at": None
            if bad_cache == "missing_update_time"
            else NOW.isoformat(),
        }
    )
    calls: list[str] = []

    async def prices(call: ServiceCall) -> ServiceResponse:
        assert call.data["config_entry"] == SOURCE
        assert call.data["areas"] == [area]
        day = call.data["date"]
        calls.append(day)
        return {area: _rows(day) if day == TODAY else []}

    market = await _market(hass, prices, area)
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
        (_rows(TOMORROW), ValueError),
    ],
)
async def test_invalid_current_day_is_not_cached(
    tmp_path: Path, payload: JsonValueType, error: type[Exception]
) -> None:
    hass = HomeAssistant(str(tmp_path))
    calls: list[str] = []

    async def prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        calls.append(day)
        if len(calls) == 1:
            return {AREA: payload}
        return {AREA: _rows(day) if day == TODAY else []}

    market = await _market(hass, prices)

    with pytest.raises(error):
        await market.async_prices(NOW)
    assert calls == [TODAY]
    assert await entry_store(hass, ENTRY_ID, "prices").async_load() is None

    rows, updated_at = await market.async_prices(NOW)
    assert [p.spot for p in rows] == [-0.025]
    assert updated_at == NOW
    assert calls == [TODAY, TODAY, TOMORROW]


@pytest.mark.asyncio
async def test_empty_today_is_retried_without_refetching_published_tomorrow(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    async def prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        calls.append(day)
        return {AREA: [] if len(calls) == 1 else _rows(day)}

    market = await _market(HomeAssistant(str(tmp_path)), prices)
    rows, updated_at = await market.async_prices(NOW)
    assert [p.start for p in rows] == [MIDNIGHT]
    assert updated_at == NOW

    at = NOW + timedelta(minutes=1)
    rows, updated_at = await market.async_prices(at)
    assert [p.start for p in rows] == [MIDNIGHT - timedelta(days=1), MIDNIGHT]
    assert updated_at == at
    assert calls == [TODAY, TOMORROW, TODAY]


@pytest.mark.asyncio
async def test_nord_pool_entry_is_looked_up_on_every_fetch(tmp_path: Path) -> None:
    sources: list[str] = []

    async def prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        sources.append(call.data["config_entry"])
        return {AREA: _rows(day) if day == TODAY else []}

    hass = HomeAssistant(str(tmp_path))
    market = await _market(hass, prices)
    retry = timedelta(minutes=30)
    at = NOW - 2 * retry  # Leaves room for two retries of tomorrow before midnight.
    cached = await market.async_prices(at)
    assert sources == [SOURCE, SOURCE]

    # Once Nord Pool stops supplying the area, cached prices outlive failed fetches.
    (original,) = hass.config_entries.async_entries("nordpool")
    hass.config_entries.async_update_entry(original, data={"areas": ["EE"]})
    assert await market.async_prices(at + retry) == cached
    assert sources == [SOURCE, SOURCE]
    with pytest.raises(KeyError):
        await MarketPrices(hass, "uncached", AREA, OSLO).async_prices(at)

    # A Nord Pool entry that was added again has a new ID and is found by its area.
    await async_add_entry(
        hass, config_entry({"areas": [AREA]}, domain="nordpool", entry_id="added again")
    )
    assert await market.async_prices(at + 2 * retry) == cached
    assert sources == [SOURCE, SOURCE, "added again"]
