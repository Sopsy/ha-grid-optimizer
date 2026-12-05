"""Shared persistent storage helpers for Grid Optimizer."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util.signal_type import SignalType

from .const import DOMAIN

STORE_NAMES = ("load", "prices", "full_charge", "savings", "battery_cost")


def entry_store[DataT: Mapping[str, Any] | Sequence[Any]](
    hass: HomeAssistant, entry_id: str, name: str
) -> Store[DataT]:
    """Return an atomic version-1 store for one config entry."""
    return Store(hass, 1, f"{DOMAIN}.{name}.{entry_id}", atomic_writes=True)


class DelayedStore[DataT: Mapping[str, Any] | Sequence[Any]]:
    """Coalesce state writes and flush pending changes when an entry unloads."""

    def __init__[RuntimeDataT](
        self,
        hass: HomeAssistant,
        entry: ConfigEntry[RuntimeDataT],
        name: str,
        data_func: Callable[[], DataT],
        *,
        delay: float = 60,
    ) -> None:
        """Bind a persistent store and register an unload flush callback."""
        self._hass = hass
        self.store: Store[DataT] = entry_store(hass, entry.entry_id, name)
        self.signal: SignalType[()] = SignalType(self.store.key)
        self._data_func = data_func
        self._delay = delay
        self._dirty = False
        entry.async_on_unload(self.async_flush)

    async def async_load(self) -> DataT | None:
        """Load persisted data from disk."""
        return await self.store.async_load()

    @callback
    def schedule(self) -> None:
        """Schedule a coalesced background write."""
        was_dirty = self._dirty
        self._dirty = True
        if self._delay:
            self.store.async_delay_save(self._produce, self._delay)
        elif not was_dirty:
            self._hass.async_create_task(
                self.async_flush(), f"Save {self.store.key}", eager_start=False
            )

    def _produce(self) -> DataT:
        self._dirty = False
        return self._data_func()

    async def async_flush(self) -> None:
        """Flush any unsaved data when the config entry unloads."""
        while self._dirty:
            await self.store.async_save(self._produce())
