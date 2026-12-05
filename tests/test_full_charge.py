"""Test full-charge tracking against real Home Assistant state and storage."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.grid_optimizer.full_charge import (
    FullChargeTracker,
    full_charge_store,
)

CELL = "sensor.minimum_cell_voltage"


async def setup(tmp_path, source, soc, cell=None):
    hass = HomeAssistant(str(tmp_path))
    entry = ConfigEntry(
        entry_id="optimizer",
        domain="grid_optimizer",
        title="Grid Optimizer",
        source="user",
        data={},
        options={},
        unique_id=None,
        version=1,
        minor_version=1,
        discovery_keys={},
        subentries_data=None,
    )
    hass.states.async_set(source, soc)
    if cell is None:
        tracker = FullChargeTracker(hass, entry, source)
    else:
        hass.states.async_set(CELL, cell, {"unit_of_measurement": "mV"})
        tracker = FullChargeTracker(hass, entry, source, CELL, 2.95)
    await tracker.async_setup()
    await hass.async_block_till_done()
    return hass, tracker


@pytest.mark.asyncio
async def test_full_charge_history_across_restart_and_source_change(
    tmp_path, monkeypatch
):
    first = now = datetime(2026, 12, 6, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)

    source = "sensor.battery"
    hass, tracker = await setup(tmp_path, source, "unavailable")
    assert tracker.low_cell_floor == 0
    assert not tracker.due(first + timedelta(days=30), 1)
    for invalid in ("101", "nan", "-1"):
        hass.states.async_set(source, invalid)
    await hass.async_block_till_done()
    assert not tracker.due(first + timedelta(days=30), 1)

    hass.states.async_set(source, "99.9")
    await hass.async_block_till_done()
    assert tracker.last_full is None
    now = first + timedelta(days=1)
    assert not tracker.due(now - timedelta(seconds=1), 1)
    assert tracker.due(now, 1) and not tracker.due(now, 0)

    hass.states.async_set(source, "100")
    hass.states.async_set(source, "99.9")
    await hass.async_block_till_done()
    assert tracker.last_full == now and not tracker.due(now, 1)

    full_at = now
    now += timedelta(days=1)
    _, restored = await setup(tmp_path, source, "99.9")
    assert restored.last_full == full_at and restored.due(now, 1)

    _, replacement = await setup(tmp_path, "sensor.other_battery", "80")
    assert replacement.last_full is None and not replacement.due(now, 1)


@pytest.mark.asyncio
async def test_low_cell_floor_survives_outage_and_only_clears_after_full(tmp_path):
    source = "sensor.battery"
    hass, tracker = await setup(tmp_path, source, "24", "3200")
    assert tracker.low_cell_floor == 0

    async def voltage(value, unit="mV"):
        hass.states.async_set(CELL, value, {"unit_of_measurement": unit})
        await hass.async_block_till_done()

    async def soc(value):
        hass.states.async_set(source, value)
        await hass.async_block_till_done()

    await voltage("2950")
    assert tracker.cell_low is True and tracker.low_cell_floor == 24
    await soc("26")
    await voltage("unavailable")
    assert tracker.cell_low is None and tracker.low_cell_floor == 24
    await voltage("2940", "A")
    assert tracker.cell_low is None and tracker.low_cell_floor == 24

    hass, tracker = await setup(tmp_path, source, "26", "2940")
    assert tracker.cell_low is True and tracker.low_cell_floor == 24
    await voltage("3.1", "V")
    await soc("23")
    await voltage("2940")
    assert tracker.low_cell_floor == 24
    await voltage("3100")
    await soc("28")
    await voltage("2940")
    assert tracker.low_cell_floor == 28
    await soc("100")
    await voltage("3100")
    assert tracker.low_cell_floor == 28
    await soc("99.9")
    await soc("100")
    assert tracker.low_cell_floor == 0
    _, restored = await setup(tmp_path, source, "100", "3100")
    assert restored.low_cell_floor == 0


@pytest.mark.asyncio
async def test_missing_soc_does_not_capture_low_cell_until_next_valid_reading(
    tmp_path: Path,
) -> None:
    source = "sensor.battery"
    hass, tracker = await setup(tmp_path, source, "24", "3200")

    hass.states.async_remove(source)
    hass.states.async_set(CELL, "2900", {"unit_of_measurement": "mV"})
    await hass.async_block_till_done()
    assert tracker.cell_low is True and tracker.low_cell_floor == 0

    hass.states.async_set(source, "18")
    await hass.async_block_till_done()
    assert tracker.low_cell_floor == 18

    hass.states.async_remove(CELL)
    hass.states.async_set(source, "100")
    await hass.async_block_till_done()
    assert tracker.cell_low is None and tracker.low_cell_floor == 18
    assert tracker.last_full is None


@pytest.mark.asyncio
async def test_invalid_stored_floor_discards_history_and_uses_live_trip(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = "sensor.battery"
    hass = HomeAssistant(str(tmp_path))
    await full_charge_store(hass, "optimizer").async_save(
        {
            "source": source,
            "first_seen": "2026-12-01T00:00:00+00:00",
            "last_full": "2026-12-02T00:00:00+00:00",
            "at_full": True,
            "low_cell_floor": 101,
            "cell_trip_captured": True,
        }
    )

    _, tracker = await setup(tmp_path, source, "24", "2900")

    assert "Could not restore battery full-charge history" in caplog.text
    assert tracker.last_full is None
    assert tracker.cell_low is True and tracker.low_cell_floor == 24
