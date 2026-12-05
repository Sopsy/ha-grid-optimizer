"""Test that delayed stores coalesce their writes without postponing them."""

from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.grid_optimizer.storage import DelayedStore, entry_store
from tests.common import ENTRY_ID, async_write_stores, config_entry


@pytest.mark.asyncio
async def test_changes_share_one_delayed_write_that_unload_flushes(
    tmp_path: Path,
) -> None:
    hass = HomeAssistant(str(tmp_path))
    data = {"value": 1}
    store = DelayedStore(hass, config_entry({}, entry_id=ENTRY_ID), "load", data.copy)

    async def saved() -> object:
        reader = entry_store(HomeAssistant(str(tmp_path)), ENTRY_ID, "load")
        return await reader.async_load()

    delay_save = store.store.async_delay_save
    with patch.object(store.store, "async_delay_save", wraps=delay_save) as arm:
        store.schedule()
        data["value"] = 2
        store.schedule()
        # Arming the delay again on every change would keep postponing the write.
        arm.assert_called_once()
        await async_write_stores(hass)
        assert await saved() == {"value": 2}

        data["value"] = 3
        store.schedule()
        assert arm.call_count == 2
    await store.async_flush()
    assert await saved() == {"value": 3}
