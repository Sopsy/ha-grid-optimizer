"""Cache published Nord Pool spot prices across reloads and restarts."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from itertools import pairwise
from typing import TypedDict

from aiohttp import ClientError
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .forecast import Price, PricedInterval, number, timestamp
from .storage import entry_store

_LOGGER = logging.getLogger(__name__)
# Nord Pool Day-Ahead auction publishes around 12:45–12:55 Oslo time (13:45–13:55 FI).
_PUBLISH_TIME = time(12, 55)
_FAST_WINDOW = timedelta(minutes=30)
_FAST_RETRY = timedelta(minutes=5)
_SLOW_RETRY = timedelta(minutes=30)
PRICE_ERRORS = (
    HomeAssistantError,
    ClientError,
    TimeoutError,
    KeyError,
    TypeError,
    ValueError,
)


@callback
def async_nordpool_areas(hass: HomeAssistant) -> dict[str, str]:
    """Map each configured price area to the enabled Nord Pool entry supplying it."""
    return {
        area: entry.entry_id
        for entry in hass.config_entries.async_entries(
            "nordpool", include_ignore=False, include_disabled=False
        )
        for area in entry.data["areas"]
    }


async def async_fetch_rows(hass: HomeAssistant, area: str, day: str) -> object:
    """Ask the Nord Pool integration for one delivery day in EUR."""
    # Raises KeyError, one of PRICE_ERRORS, once Nord Pool stops supplying the area.
    source = async_nordpool_areas(hass)[area]
    async with asyncio.timeout(15):
        response = await hass.services.async_call(
            "nordpool",
            "get_prices_for_date",
            {"config_entry": source, "date": day, "areas": [area], "currency": "EUR"},
            blocking=True,
            return_response=True,
        )
    return (response or {}).get(area, [])


class PriceStorage(TypedDict):
    """Raw EUR/kWh prices cached for one price area."""

    area: str
    days: dict[str, list[tuple[str, str, float]]]
    updated_at: str | None


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    """Tariff-adjusted schedule and the price currently published to entities."""

    prices: tuple[PricedInterval, ...]
    updated_at: datetime
    price_rows: list[dict[str, object]]
    tariff_ready: bool
    current_price: PricedInterval | None = None


class MarketPrices:
    """Fetch missing delivery days and retain only today's and tomorrow's prices."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, area: str, zone: tzinfo
    ) -> None:
        self._hass = hass
        self._store: Store[PriceStorage] = entry_store(hass, entry_id, "prices")
        self._area = area
        self._zone = zone
        self._days: dict[str, list[Price]] = {}
        self._updated_at: datetime | None = None
        self._retry: dict[str, datetime] = {}

    def _dates(self, now: datetime) -> tuple[str, str]:
        today = now.astimezone(self._zone).date()
        return today.isoformat(), (today + timedelta(days=1)).isoformat()

    def _day_bounds(self, day: str) -> tuple[datetime, datetime]:
        midnight = datetime.fromisoformat(day).replace(tzinfo=self._zone)
        return midnight.astimezone(UTC), (midnight + timedelta(days=1)).astimezone(UTC)

    def _normalize(self, day: str, prices: list[Price]) -> list[Price]:
        start, end = self._day_bounds(day)
        if any(not start <= price.start < price.end <= end for price in prices):
            raise ValueError("Invalid Nord Pool delivery interval")
        return sorted(set(prices))

    def _complete(self, day: str, prices: list[Price]) -> bool:
        start, end = self._day_bounds(day)
        return (
            prices[0].start == start
            and prices[-1].end == end
            and all(left.end == right.start for left, right in pairwise(prices))
        )

    async def async_load(self, now: datetime) -> None:
        """Restore the cache if it belongs to the currently configured area."""
        try:
            stored = await self._store.async_load()
            if not isinstance(stored, dict) or stored.get("area") != self._area:
                return
            days = {}
            for day in self._dates(now):
                if rows := stored["days"].get(day):
                    days[day] = self._normalize(
                        day,
                        [
                            Price(timestamp(start), timestamp(end), number(spot))
                            for start, end, spot in rows
                        ],
                    )
            updated_at = None
            if days:
                if (value := stored["updated_at"]) is None:
                    raise ValueError("Missing cached price update timestamp")
                updated_at = timestamp(value)
            self._days, self._updated_at = days, updated_at
        except (
            HomeAssistantError,
            OSError,
            AttributeError,
            KeyError,
            TypeError,
            ValueError,
        ):
            _LOGGER.warning(
                "Could not read cached Nord Pool prices; fetching them again",
                exc_info=True,
            )

    async def async_prices(self, now: datetime) -> tuple[list[Price], datetime | None]:
        """Return ordered, deduplicated intervals for today and tomorrow."""
        today, tomorrow = days = self._dates(now)
        publish_at = datetime.combine(
            datetime.fromisoformat(today), _PUBLISH_TIME, self._zone
        ).astimezone(UTC)
        changed = False
        for day in self._days.keys() - days:
            del self._days[day]
            changed = True
        for day in self._retry.keys() - days:
            del self._retry[day]
        for day in days:
            cached = self._days.get(day, [])
            if cached and self._complete(day, cached):
                continue
            if day == tomorrow and now < publish_at:
                continue
            if (
                retry_at := self._retry.get(day)
            ) and retry_at - _SLOW_RETRY <= now < retry_at:
                continue
            try:
                prices = await self._async_fetch(day)
            except PRICE_ERRORS:
                if day == today and not cached:
                    raise
                prices = []
                _LOGGER.debug(
                    "Nord Pool prices for %s are unavailable", day, exc_info=True
                )
            if prices and prices != cached:
                self._days[day] = prices
                self._updated_at = now
                changed = True
            if prices and self._complete(day, prices):
                self._retry.pop(day, None)
            elif day == tomorrow or prices or cached:
                delay = (
                    _FAST_RETRY
                    if day == tomorrow and now < publish_at + _FAST_WINDOW
                    else _SLOW_RETRY
                )
                self._retry[day] = now + delay
        if changed:
            await self._async_save()
        return self._days.get(today, []) + self._days.get(
            tomorrow, []
        ), self._updated_at

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "area": self._area,
                "days": {
                    day: [
                        (p.start.isoformat(), p.end.isoformat(), p.spot) for p in prices
                    ]
                    for day, prices in self._days.items()
                },
                "updated_at": self._updated_at.isoformat()
                if self._updated_at
                else None,
            }
        )

    async def _async_fetch(self, day: str) -> list[Price]:
        rows = await async_fetch_rows(self._hass, self._area, day)
        if not isinstance(rows, list):
            raise TypeError("Expected a list of Nord Pool delivery intervals")
        prices = []
        for row in rows:
            if not isinstance(row, dict):
                raise TypeError("Expected a Nord Pool delivery interval mapping")
            prices.append(
                Price(
                    timestamp(row["start"]),
                    timestamp(row["end"]),
                    number(row["price"]) / 1000,
                )
            )
        return self._normalize(day, prices)
