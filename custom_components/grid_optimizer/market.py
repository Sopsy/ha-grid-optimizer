"""Cache published Nord Pool spot prices across reloads and restarts."""

import asyncio
import logging
from datetime import datetime, timedelta, tzinfo
from typing import TypedDict

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .forecast import Price, number, timestamp

_LOGGER = logging.getLogger(__name__)
_RETRY = timedelta(minutes=30)


class PriceStorage(TypedDict):
    """Raw EUR/kWh prices and retry state for one Nord Pool source."""

    source: str
    area: str
    days: dict[str, list[tuple[str, str, float]]]
    updated_at: str | None
    tomorrow_retry: tuple[str, str] | None


def price_store(hass: HomeAssistant, entry_id: str) -> Store[PriceStorage]:
    """Return the persistent cache for this Grid Optimizer entry."""
    return Store(hass, 1, f"{DOMAIN}.prices.{entry_id}", atomic_writes=True)


class MarketPrices:
    """Fetch missing delivery days and retain only today's and tomorrow's prices."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, source: str, area: str, zone: tzinfo
    ) -> None:
        self._hass = hass
        self._store = price_store(hass, entry_id)
        self._source = source
        self._area = area
        self._zone = zone
        self._days: dict[str, list[Price]] = {}
        self._updated_at: datetime | None = None
        self._tomorrow_retry: tuple[str, datetime] | None = None

    def _dates(self, now: datetime) -> tuple[str, str]:
        today = now.astimezone(self._zone).date()
        return today.isoformat(), (today + timedelta(days=1)).isoformat()

    async def async_load(self, now: datetime) -> None:
        """Restore the cache if it belongs to the currently configured source."""
        try:
            stored = await self._store.async_load()
            if (
                not isinstance(stored, dict)
                or stored.get("source") != self._source
                or stored.get("area") != self._area
            ):
                return
            days = {}
            for day in self._dates(now):
                if rows := stored["days"].get(day):
                    prices = [
                        Price(timestamp(start), timestamp(end), number(spot))
                        for start, end, spot in rows
                    ]
                    if any(price.start >= price.end for price in prices):
                        raise ValueError("Invalid cached delivery interval")
                    days[day] = prices
            updated_at = None
            if days:
                if (value := stored["updated_at"]) is None:
                    raise ValueError("Missing cached price update timestamp")
                updated_at = timestamp(value)
            retry = stored["tomorrow_retry"]
            self._tomorrow_retry = (retry[0], timestamp(retry[1])) if retry else None
            self._days, self._updated_at = days, updated_at
        except (
            HomeAssistantError,
            OSError,
            AttributeError,
            IndexError,
            KeyError,
            TypeError,
            ValueError,
        ):
            _LOGGER.warning(
                "Could not read cached Nord Pool prices; fetching them again",
                exc_info=True,
            )

    async def async_prices(self, now: datetime) -> tuple[list[Price], datetime | None]:
        """Use published prices from disk or fetch dates missing from the cache."""
        today, tomorrow = self._dates(now)
        changed = False
        for day in self._days.keys() - {today, tomorrow}:
            del self._days[day]
            changed = True
        for day in (today, tomorrow):
            if day in self._days:
                continue
            if day == tomorrow and self._tomorrow_retry:
                retry_day, retry_at = self._tomorrow_retry
                if retry_day == day and retry_at - _RETRY <= now < retry_at:
                    continue
            try:
                prices = await self._async_fetch(day)
            except HomeAssistantError, TimeoutError, KeyError, TypeError, ValueError:
                if day == today:
                    raise
                prices = []
                _LOGGER.debug(
                    "Tomorrow's Nord Pool prices are unavailable", exc_info=True
                )
            if prices:
                self._days[day] = prices
                self._updated_at = now
                if day == tomorrow:
                    self._tomorrow_retry = None
                changed = True
            elif day == tomorrow:
                self._tomorrow_retry = (day, now + _RETRY)
                changed = True
        if changed:
            retry = self._tomorrow_retry
            await self._store.async_save(
                {
                    "source": self._source,
                    "area": self._area,
                    "days": {
                        day: [
                            (p.start.isoformat(), p.end.isoformat(), p.spot)
                            for p in prices
                        ]
                        for day, prices in self._days.items()
                    },
                    "updated_at": self._updated_at.isoformat()
                    if self._updated_at
                    else None,
                    "tomorrow_retry": (retry[0], retry[1].isoformat())
                    if retry
                    else None,
                }
            )
        return self._days.get(today, []) + self._days.get(
            tomorrow, []
        ), self._updated_at

    async def _async_fetch(self, day: str) -> list[Price]:
        async with asyncio.timeout(15):
            response = await self._hass.services.async_call(
                "nordpool",
                "get_prices_for_date",
                {
                    "config_entry": self._source,
                    "date": day,
                    "areas": [self._area],
                    "currency": "EUR",
                },
                blocking=True,
                return_response=True,
            )
        rows = (response or {}).get(self._area, [])
        if not isinstance(rows, list):
            raise TypeError("Expected a list of Nord Pool delivery intervals")
        prices = []
        for row in rows:
            if not isinstance(row, dict):
                raise TypeError("Expected a Nord Pool delivery interval mapping")
            start, end = row["start"], row["end"]
            if not isinstance(start, (str, datetime)) or not isinstance(
                end, (str, datetime)
            ):
                raise ValueError("Expected Nord Pool delivery timestamps")
            prices.append(
                Price(timestamp(start), timestamp(end), number(row["price"]) / 1000)
            )
        if any(price.start >= price.end for price in prices):
            raise ValueError("Nord Pool returned an invalid delivery interval")
        return prices
