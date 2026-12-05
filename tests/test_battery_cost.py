"""Verify measured battery cost, accounting and persistence."""

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.grid_optimizer.battery_cost import BatteryCostTracker
from custom_components.grid_optimizer.forecast import PricedInterval
from custom_components.grid_optimizer.storage import entry_store

START = datetime(2026, 12, 7, tzinfo=UTC)
STEP = timedelta(minutes=5)


def _entry(
    *,
    invert: bool = False,
    pv: str | None = "sensor.solar",
    capacity: float = 10,
    charge_efficiency: float = 80,
) -> ConfigEntry[None]:
    data: dict[str, object] = {
        "soc": "sensor.soc",
        "load": "sensor.house",
        "battery_power": "sensor.battery",
        "invert_battery_power": invert,
        "capacity": capacity,
        "charge_efficiency": charge_efficiency,
        "discharge_efficiency": 90,
        "wear": 0.01,
    }
    if pv is not None:
        data["pv_power"] = pv
    return ConfigEntry(
        entry_id="optimizer",
        domain="grid_optimizer",
        title="Grid Optimizer",
        source="user",
        data=data,
        options={},
        unique_id=None,
        version=1,
        minor_version=1,
        discovery_keys={},
        subentries_data=None,
    )


@pytest.mark.asyncio
async def test_blends_grid_and_solar_cost_and_converts_to_ac(tmp_path) -> None:
    hass = HomeAssistant(str(tmp_path))
    tracker = BatteryCostTracker(hass, _entry())
    prices = (
        PricedInterval(START - STEP, START, 0.1, 0.15, 0.20, 0.1),
        PricedInterval(START, START + STEP / 2, 0.1, 0.15, 0.24, 0.1),
        PricedInterval(START + STEP / 2, START + STEP, 0.2, 0.25, 0.40, 0.2),
    )
    tracker.update(START, 20, 4, 0, prices)
    assert tracker.value is None  # No guessed acquisition price for starting charge.
    assert tracker.priced_fraction == 0
    # 4 kW DC needs 5 kW AC, of which half is solar. The mixed buy rate is .32.
    tracker.update(START + STEP, 40, 4, 2.5, prices)
    assert tracker.value == pytest.approx((0.32 / 2 / 0.8 + 0.01) / 0.9)
    assert tracker.priced_fraction == 0.5
    # Another 20 points all from PV, even if there is no current grid price.
    tracker.update(START + 2 * STEP, 60, 4, 5, ())
    expected = (0.1 + 0.01) / 0.9
    assert tracker.value == pytest.approx(expected)
    assert tracker.priced_fraction == pytest.approx(2 / 3)
    tracker.update(START + 3 * STEP, 30, -4, 0, ())
    assert tracker.value == pytest.approx(expected)
    assert tracker.priced_fraction == pytest.approx(2 / 3)

    await hass.async_stop(force=True)
    restored = HomeAssistant(str(tmp_path))
    tracker = BatteryCostTracker(restored, _entry())
    await tracker.async_load()
    # A gain while offline adds unknown inventory, not free solar.
    tracker.update(START + timedelta(hours=1), 40, 4, 5, ())
    assert tracker.value == pytest.approx(expected)
    assert tracker.priced_fraction == pytest.approx(0.5)
    tracker.update(START + timedelta(hours=1) + STEP, 0, -4, 0, ())
    assert tracker.value is None
    assert tracker.priced_fraction is None
    await restored.async_stop(force=True)


@pytest.mark.asyncio
async def test_paid_charging_and_gaps_do_not_invent_costs(tmp_path) -> None:
    hass = HomeAssistant(str(tmp_path))
    tracker = BatteryCostTracker(hass, _entry())
    prices = (PricedInterval(START, START + 2 * STEP, -0.7, -0.5, -0.4, -0.7),)
    tracker.update(START, 0, None, None, prices)
    tracker.update(START + STEP, 10, 4, 0, prices)
    expected = (-0.4 / 0.8 + 0.01) / 0.9
    assert tracker.value == pytest.approx(expected)
    assert tracker.priced_fraction == 1

    tracker.update(START + 2 * STEP, 20, 4, None, prices)  # Missing solar or load.
    assert tracker.value == pytest.approx(expected)
    assert tracker.priced_fraction == 0.5
    tracker.update(START + 3 * STEP, 30, 4, 0, prices)  # No published price.
    assert tracker.priced_fraction == pytest.approx(1 / 3)
    later = (PricedInterval(START + 5 * STEP, START + 7 * STEP, 0, 0, 0, 0),)
    tracker.update(START + 4 * STEP, 40, 4, 0, later)  # Price starts in the future.
    assert tracker.priced_fraction == 0.25
    tracker.update(START + 6 * STEP, 50, 4, 5, later)  # Missed refresh.
    assert tracker.priced_fraction == 0.2
    tracker.update(START + 7 * STEP, None, None, None, later)
    assert tracker.value is None
    tracker.update(START + 8 * STEP, 60, 4, 5, later)  # Do not bridge invalid SOC.
    assert tracker.value == pytest.approx(expected)
    assert tracker.priced_fraction == pytest.approx(1 / 6)
    await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_incompatible_or_invalid_persisted_inventory(tmp_path, caplog) -> None:
    hass = HomeAssistant(str(tmp_path))
    entry = _entry()
    store = entry_store(hass, entry.entry_id, "battery_cost")
    scope = (
        "sensor.soc",
        "sensor.battery",
        False,
        "sensor.solar",
        False,
        "sensor.house",
        False,
        80.0,
    )
    await store.async_save({"scope": scope, "inventory": (50, 50, 0.25)})
    # Changing rated capacity keeps cost history; changing sign or efficiency resets it.
    same_cost = BatteryCostTracker(hass, _entry(capacity=20))
    await same_cost.async_load()
    same_cost.update(START, 50, 0, 0, ())
    assert same_cost.value == pytest.approx((0.25 + 0.01) / 0.9)

    changed_eff = BatteryCostTracker(hass, _entry(charge_efficiency=90))
    await changed_eff.async_load()
    changed_eff.update(START, 50, 4, 0, ())
    assert changed_eff.value is None

    changed = BatteryCostTracker(hass, _entry(invert=True))
    await changed.async_load()
    changed.update(START, 50, 4, 0, ())
    assert changed.value is None

    await store.async_save({"scope": scope, "inventory": (20, 30, 0.25)})
    tracker = BatteryCostTracker(hass, entry)
    await tracker.async_load()
    tracker.update(START, 50, 4, 0, ())
    assert tracker.value is None
    assert "Could not restore battery energy cost" in caplog.text
    await hass.async_stop(force=True)
