"""Test full-charge tracking against real Home Assistant state and storage."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.grid_optimizer.full_charge import FullChargeTracker
from custom_components.grid_optimizer.storage import entry_store

CELL = "sensor.minimum_cell_voltage"
SOC = "sensor.battery"
POWER = "sensor.battery_power"
ENTRY_ID = "optimizer"


async def setup(
    tmp_path: Path,
    soc: str,
    cell: str | None = None,
    *,
    source: str = SOC,
    power_source: str | None = None,
    invert_power: bool = False,
) -> tuple[HomeAssistant, FullChargeTracker[None]]:
    hass = HomeAssistant(str(tmp_path))
    data: dict[str, object] = {
        "soc": source,
        "invert_battery_power": invert_power,
    }
    if cell is not None:
        data["min_cell_voltage"] = CELL
    if power_source is not None:
        data["battery_power"] = power_source
    entry: ConfigEntry[None] = ConfigEntry(
        entry_id=ENTRY_ID,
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
    hass.states.async_set(source, soc)
    if cell is not None:
        hass.states.async_set(CELL, cell, {"unit_of_measurement": "mV"})
    tracker = FullChargeTracker(hass, entry)
    await tracker.async_setup()
    await hass.async_block_till_done()
    return hass, tracker


async def _set_reading(
    hass: HomeAssistant, entity: str, value: str, unit: str | None = None
) -> None:
    hass.states.async_set(
        entity, value, {"unit_of_measurement": unit} if unit else None
    )
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_full_charge_history_across_restart_and_source_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = now = datetime(2026, 12, 6, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)

    hass, tracker = await setup(tmp_path, "unavailable")
    assert tracker.low_cell_floor == 0
    assert tracker.async_maintenance_deadline(now, 14) is None
    for invalid in ("0", "101", "nan", "-1"):
        await _set_reading(hass, SOC, invalid)
        assert tracker.read_soc() is None
        assert tracker.async_maintenance_deadline(now, 14) is None

    await _set_reading(hass, SOC, "99.9")
    assert tracker.last_full is None
    assert tracker.async_maintenance_deadline(now, 0) is None
    deadline = first + timedelta(days=1)
    assert tracker.async_maintenance_deadline(now, 14) == deadline
    await hass.async_block_till_done()

    now += timedelta(hours=12)
    hass, tracker = await setup(tmp_path, "unavailable")
    assert tracker.async_maintenance_deadline(now, 14) is None
    await _set_reading(hass, SOC, "99.9")
    assert tracker.async_maintenance_deadline(now, 14) == deadline
    now = deadline + timedelta(hours=1)
    assert tracker.async_maintenance_deadline(now, 14) == deadline

    hass.states.async_set(SOC, "100")
    hass.states.async_set(SOC, "99.9")
    await hass.async_block_till_done()
    assert tracker.last_full == now
    assert tracker.async_maintenance_deadline(now, 14) is None

    full_at = now
    now += timedelta(days=14)
    hass, restored = await setup(tmp_path, "99.9")
    assert restored.last_full == full_at
    assert restored.async_maintenance_deadline(now - timedelta(seconds=1), 14) is None
    assert restored.async_maintenance_deadline(now, 14) == now + timedelta(days=1)
    assert restored.async_maintenance_deadline(now, 0) is None
    await hass.async_block_till_done()

    _, replacement = await setup(tmp_path, "80", source="sensor.other_battery")
    assert replacement.last_full is None
    assert replacement.async_maintenance_deadline(now, 14) == now + timedelta(days=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(("minutes", "invert"), [(90, False), (420, False), (90, True)])
async def test_top_off_learns_completed_active_charge_time(
    tmp_path, monkeypatch, minutes, invert
):
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass, tracker = await setup(
        tmp_path, "100", power_source=POWER, invert_power=invert
    )
    charge = "-13000" if invert else "13000"

    async def report(entity, value, attributes=None):
        hass.states.async_set(entity, value, attributes, timestamp=now.timestamp())
        await hass.async_block_till_done()

    now += timedelta(days=14)
    await report(SOC, "98")
    assert tracker.top_off_hours(now) == 2
    watts = {"unit_of_measurement": "W"}
    await report(POWER, charge, watts)
    await report(SOC, "99")
    for _ in range(minutes // 5):
        now += timedelta(minutes=5)
        await report(POWER, charge, watts)
    assert tracker.top_off_hours(now) == pytest.approx(max(0.25, 2 - minutes / 60))
    await report(POWER, "0", watts)  # Power can stop before the SOC report arrives.
    now += timedelta(seconds=5)
    await report(SOC, "100")
    assert tracker.last_full == now

    _, restored = await setup(tmp_path, "98", power_source=POWER, invert_power=invert)
    learned = minutes / 60 * 1.2
    assert restored.top_off_hours(now) == 0
    assert restored.top_off_hours(now + timedelta(days=14)) == pytest.approx(learned)
    assert restored.top_off_hours(now + timedelta(days=1)) < learned
    assert restored.top_off_hours(now + timedelta(days=28)) == pytest.approx(learned)
    _, changed = await setup(tmp_path, "98", power_source="sensor.other_power")
    assert changed.top_off_hours(now + timedelta(days=14)) == 2
    _, flipped = await setup(
        tmp_path, "98", power_source=POWER, invert_power=not invert
    )
    assert flipped.last_full == now
    assert flipped.top_off_hours(now + timedelta(days=14)) == 2

    now += timedelta(days=14)
    await report(SOC, "98")
    await report(POWER, charge, watts)
    await report(SOC, "99")
    for _ in range(minutes // 5 + 20):
        now += timedelta(minutes=5)
        await report(POWER, charge, watts)
    assert tracker.top_off_hours(now) == 0.25
    assert tracker.last_full < now


@pytest.mark.asyncio
async def test_top_off_falls_back_to_linear_only_without_history(tmp_path, monkeypatch):
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    _, tracker = await setup(tmp_path, "98", power_source=POWER)
    assert tracker.top_off_hours(now) == 2  # Unknown age.

    _, tracker = await setup(tmp_path, "100", power_source=POWER)
    for days, hours in [(0, 0), (7, 1), (14, 2), (28, 4)]:
        assert tracker.top_off_hours(now + timedelta(days=days)) == hours


@pytest.mark.asyncio
async def test_top_off_uses_observed_curve_and_expires_old_sessions(
    tmp_path, monkeypatch
):
    now = datetime(2026, 11, 30, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass = HomeAssistant(str(tmp_path))
    await entry_store(hass, ENTRY_ID, "full_charge").async_save(
        {
            "source": SOC,
            "last_full": now.isoformat(),
            "at_full": False,
            "deadline": None,
            "low_cell_floor": 0,
            "cell_trip_captured": False,
            "power_source": POWER,
            "top_off_sessions": [
                ((now - timedelta(days=731)).isoformat(), 60, 11),
                ((now - timedelta(days=400)).isoformat(), 28, 3),
                ((now - timedelta(days=380)).isoformat(), 28, 3),
                ((now - timedelta(days=360)).isoformat(), 28, 7),
                *[
                    ((now - timedelta(days=14 * i)).isoformat(), 14, 2.5)
                    for i in range(18, 0, -1)
                ],
                (now.isoformat(), 7, 0.5),
            ],
        }
    )
    _, tracker = await setup(tmp_path, "98", power_source=POWER)
    for days, hours in [(7, 0.6), (14, 3), (21, 3.3), (28, 3.6), (60, 8.4)]:
        assert tracker.top_off_hours(now + timedelta(days=days)) == pytest.approx(hours)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interrupt", ["idle", "discharge", "gap", "unavailable", "restart"]
)
async def test_top_off_does_not_learn_from_interrupted_charge(
    tmp_path, monkeypatch, interrupt
):
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass, tracker = await setup(tmp_path, "98", power_source=POWER)
    kw = {"unit_of_measurement": "kW"}

    async def report(entity, value, attributes=None):
        hass.states.async_set(entity, value, attributes, timestamp=now.timestamp())
        await hass.async_block_till_done()

    await report(POWER, "12", kw)
    await report(SOC, "99")
    now += timedelta(minutes=4)
    if interrupt == "gap":
        now += timedelta(minutes=6)
    elif interrupt == "restart":
        hass, tracker = await setup(tmp_path, "99", power_source=POWER)
    else:
        value = {"idle": "0", "discharge": "-1", "unavailable": "unavailable"}[
            interrupt
        ]
        await report(POWER, value, kw)
        now += timedelta(minutes=1)
    await report(POWER, "12", kw)
    now += timedelta(minutes=4)
    await report(SOC, "100")
    assert tracker.last_full == now
    assert tracker.top_off_hours(now + timedelta(days=14)) == 2


@pytest.mark.asyncio
async def test_low_cell_floor_survives_outage_and_only_clears_after_full(
    tmp_path: Path,
) -> None:
    hass, tracker = await setup(tmp_path, "24", "3200")
    assert tracker.low_cell_floor == 0

    async def voltage(value: str, unit: str = "mV") -> None:
        await _set_reading(hass, CELL, value, unit)

    async def soc(value: str) -> None:
        await _set_reading(hass, SOC, value)

    await voltage("2950")
    assert tracker.cell_low is True and tracker.low_cell_floor == 24
    await soc("26")
    for value, unit in (("unavailable", "mV"), ("2940", "A"), ("0", "mV")):
        await voltage(value, unit)
        assert tracker.cell_low is None and not tracker.floor_ready
        assert tracker.low_cell_floor == 24

    hass, tracker = await setup(tmp_path, "26", "2940")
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
    _, restored = await setup(tmp_path, "100", "3100")
    assert restored.low_cell_floor == 0


@pytest.mark.asyncio
async def test_missing_soc_does_not_capture_low_cell_until_next_valid_reading(
    tmp_path: Path,
) -> None:
    hass, tracker = await setup(tmp_path, "24", "3200")

    hass.states.async_remove(SOC)
    hass.states.async_set(CELL, "2900", {"unit_of_measurement": "mV"})
    await hass.async_block_till_done()
    assert tracker.cell_low is True and not tracker.floor_ready
    assert tracker.low_cell_floor == 0

    await _set_reading(hass, SOC, "18")
    assert tracker.floor_ready and tracker.low_cell_floor == 18

    hass.states.async_remove(CELL)
    hass.states.async_set(SOC, "100")
    await hass.async_block_till_done()
    assert tracker.cell_low is None and tracker.low_cell_floor == 18
    assert tracker.last_full is None


@pytest.mark.asyncio
async def test_top_off_preserved_when_cell_voltage_recovers_at_100_soc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass, tracker = await setup(tmp_path, "98", "3200", power_source=POWER)
    kw = {"unit_of_measurement": "kW"}

    async def report(entity: str, value: str, attributes: dict[str, str] | None = None):
        hass.states.async_set(entity, value, attributes, timestamp=now.timestamp())
        await hass.async_block_till_done()

    await report(POWER, "10", kw)
    await report(SOC, "99")
    for _ in range(6):
        now += timedelta(minutes=5)
        await report(POWER, "10", kw)
    await report(POWER, "0", kw)
    await report(CELL, "unavailable", {"unit_of_measurement": "mV"})
    await report(SOC, "100")
    assert tracker.last_full is None
    now += timedelta(seconds=5)
    await report(CELL, "3350", {"unit_of_measurement": "mV"})
    assert tracker.last_full == now
    assert tracker.top_off_hours(now + timedelta(days=14)) == pytest.approx(0.6)


@pytest.mark.asyncio
async def test_invalid_stored_floor_discards_history_and_uses_live_trip(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    hass = HomeAssistant(str(tmp_path))
    await entry_store(hass, ENTRY_ID, "full_charge").async_save(
        {
            "source": SOC,
            "last_full": "2026-12-02T00:00:00+00:00",
            "at_full": True,
            "deadline": None,
            "low_cell_floor": 101,
            "cell_trip_captured": True,
        }
    )

    _, tracker = await setup(tmp_path, "24", "2900")

    assert "Could not restore battery full-charge history" in caplog.text
    assert tracker.last_full is None
    assert tracker.cell_low is True and tracker.low_cell_floor == 24
