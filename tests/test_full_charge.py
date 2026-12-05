"""Test full-charge tracking against real Home Assistant state and storage."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.grid_optimizer.full_charge import FullChargeTracker
from custom_components.grid_optimizer.optimizer import SocScale
from custom_components.grid_optimizer.storage import entry_store
from tests.common import ENTRY_ID, async_write_stores, config_entry

CELL = "sensor.minimum_cell_voltage"
SOC = "sensor.battery"
POWER = "sensor.battery_power"
KW = {"unit_of_measurement": "kW"}


async def setup(
    tmp_path: Path,
    soc: str,
    cell: str | None = None,
    *,
    source: str = SOC,
    power_source: str | None = None,
    invert_power: bool = False,
    capacity: float = 100,
) -> tuple[HomeAssistant, FullChargeTracker]:
    hass = HomeAssistant(str(tmp_path))
    data: dict[str, object] = {
        "soc": source,
        "capacity": capacity,
        "low_cell_voltage": 2.95,
        "invert_battery_power": invert_power,
    }
    if cell is not None:
        data["min_cell_voltage"] = CELL
    if power_source is not None:
        data["battery_power"] = power_source
    hass.states.async_set(source, soc)
    if cell is not None:
        hass.states.async_set(CELL, cell, {"unit_of_measurement": "mV"})
    tracker = FullChargeTracker(hass, config_entry(data, entry_id=ENTRY_ID))
    await tracker.async_setup()
    await hass.async_block_till_done()
    return hass, tracker


def saved_state(**changes: object) -> dict[str, object]:
    """Return stored tracker state for the default SOC and power sensors."""
    return {
        "source": SOC,
        "last_full": None,
        "at_full": False,
        "deadline": None,
        "low_cell_floor": 0,
        "cell_trip_captured": False,
        "top_off_scope": [POWER, False, 100],
        "partial_top_off_kwh": 0,
        "top_off_sessions": [],
        **changes,
    }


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
        assert tracker.soc is None
        assert tracker.async_maintenance_deadline(now, 14) is None

    await _set_reading(hass, SOC, "99.9")
    assert tracker.last_full is None
    assert tracker.async_maintenance_deadline(now, 0) is None
    deadline = first + timedelta(days=1)
    assert tracker.async_maintenance_deadline(now, 14) == deadline
    await async_write_stores(hass)

    now += timedelta(hours=12)
    hass, tracker = await setup(tmp_path, "unavailable")
    assert tracker.async_maintenance_deadline(now, 14) is None
    await _set_reading(hass, SOC, "99.9")
    assert tracker.async_maintenance_deadline(now, 14) == deadline
    now = deadline + timedelta(hours=1)
    assert tracker.async_maintenance_deadline(now, 14) == deadline

    hass.states.async_set(SOC, "100")
    hass.states.async_set(SOC, "99.9")
    await async_write_stores(hass)
    assert tracker.last_full == now
    assert tracker.async_maintenance_deadline(now, 14) is None

    full_at = now
    now += timedelta(days=14)
    hass, restored = await setup(tmp_path, "99.9")
    assert restored.last_full == full_at
    assert restored.async_maintenance_deadline(now - timedelta(seconds=1), 14) is None
    assert restored.async_maintenance_deadline(now, 14) == now + timedelta(days=1)
    assert restored.async_maintenance_deadline(now, 0) is None
    await async_write_stores(hass)

    _, replacement = await setup(tmp_path, "80", source="sensor.other_battery")
    assert replacement.last_full is None
    assert replacement.async_maintenance_deadline(now, 14) == now + timedelta(days=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("minutes", "invert", "end_kw"), [(120, False, 15), (420, False, 3), (90, True, 15)]
)
async def test_top_off_learns_completed_active_charge_time_and_energy(
    tmp_path, monkeypatch, minutes, invert, end_kw
):
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass, tracker = await setup(
        tmp_path, "100", power_source=POWER, invert_power=invert
    )
    sign = -1 if invert else 1
    charge, finish = str(sign * 15000), str(sign * end_kw * 1000)

    async def report(entity, value, attributes=None):
        hass.states.async_set(entity, value, attributes, timestamp=now.timestamp())
        await hass.async_block_till_done()

    now += timedelta(days=14)
    await report(SOC, "98")
    assert tracker.top_off_hours(now) == 2
    watts = {"unit_of_measurement": "W"}
    await report(POWER, charge, watts)
    await report(SOC, "99")
    for i in range(1, minutes // 5 + 1):
        now += timedelta(minutes=5)
        await report(POWER, charge if i * 5 < minutes / 2 else finish, watts)
    assert tracker.top_off_hours(now) == pytest.approx(max(0.25, 2 - minutes / 60))
    await report(POWER, "0", watts)  # Power can stop before the SOC report arrives.
    now += timedelta(seconds=5)
    await report(SOC, "100")
    assert tracker.last_full == now
    await async_write_stores(hass)

    _, restored = await setup(tmp_path, "98", power_source=POWER, invert_power=invert)
    hours, kwh = minutes / 60 * 1.2, minutes / 120 * (15 + end_kw)
    assert restored.top_off_hours(now) == 0
    assert restored.top_off_hours(now + timedelta(days=14)) == pytest.approx(hours)
    assert restored.top_off_hours(now + timedelta(days=1)) < hours
    assert restored.top_off_hours(now + timedelta(days=28)) == pytest.approx(hours)
    assert restored.top_off_kwh(now) == 0
    assert restored.top_off_kwh(now + timedelta(days=14)) == pytest.approx(kwh)
    for changes in (
        {"power_source": "sensor.other_power"},
        {"power_source": POWER, "invert_power": not invert},
        {"power_source": POWER, "invert_power": invert, "capacity": 50},
    ):
        _, changed = await setup(tmp_path, "98", **changes)
        assert changed.last_full == now
        assert changed.top_off_hours(now + timedelta(days=14)) == 2
        assert changed.top_off_kwh(now + timedelta(days=14)) is None

    now += timedelta(days=14)
    await report(SOC, "98")
    await report(POWER, charge, watts)
    await report(SOC, "99")
    for step in range(1, minutes // 5 + 21):
        now += timedelta(minutes=5)
        await report(POWER, charge, watts)
        if step == 12:
            # An hour at 15 kW is credited while the battery still reports 99%.
            scale = tracker.soc_scale(now, 100, 0)
            assert scale is not None
            assert scale.to_stored(99) == pytest.approx(100 - kwh + 15)
    # A top-off that outlasts the learned time and energy does not report full early.
    assert tracker.top_off_hours(now) == 0.25
    assert tracker.soc_scale(now, 100, 0) == SocScale(0, (99, 99))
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
    assert tracker.top_off_kwh(now + timedelta(days=14)) is None
    _, unmeasured = await setup(tmp_path, "100")
    assert unmeasured.top_off_hours(now + timedelta(days=14)) is None


@pytest.mark.asyncio
async def test_top_off_uses_observed_curve_and_expires_old_sessions(
    tmp_path, monkeypatch
):
    now = datetime(2026, 11, 30, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass = HomeAssistant(str(tmp_path))

    def session(days_ago: int, drift_days: float, hours: float):
        at = now - timedelta(days=days_ago)
        return at.isoformat(), drift_days, hours, 10 * hours

    await entry_store(hass, ENTRY_ID, "full_charge").async_save(
        saved_state(
            last_full=now.isoformat(),
            top_off_sessions=[
                session(731, 60, 11),
                session(400, 28, 3),
                session(380, 28, 3),
                session(360, 28, 7),
                *[session(14 * i, 14, 2.5) for i in range(18, 0, -1)],
                session(0, 7, 0.5),
            ],
        )
    )
    _, tracker = await setup(tmp_path, "98", power_source=POWER)
    # Beyond the oldest observed age, the last typical top-off is held.
    for days, hours in [(7, 0.5), (14, 2.5), (21, 2.75), (28, 3), (60, 3)]:
        at = now + timedelta(days=days)
        assert tracker.top_off_hours(at) == pytest.approx(1.2 * hours)
        assert tracker.top_off_kwh(at) == pytest.approx(10 * hours)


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

    async def report(entity, value, attributes=None):
        hass.states.async_set(entity, value, attributes, timestamp=now.timestamp())
        await hass.async_block_till_done()

    await report(POWER, "12", KW)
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
        await report(POWER, value, KW)
        now += timedelta(minutes=1)
    await report(POWER, "12", KW)
    now += timedelta(minutes=4)
    await report(SOC, "100")
    assert tracker.last_full == now
    assert tracker.top_off_hours(now + timedelta(days=14)) == 2
    assert tracker.top_off_kwh(now + timedelta(days=14)) is None


@pytest.mark.asyncio
async def test_low_cell_floor_survives_outage_and_only_clears_after_full(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    hass, tracker = await setup(tmp_path, "24", "3200")
    assert tracker.low_cell_floor == 0
    assert tracker.soc_scale(now, 100, 10) == SocScale()

    async def voltage(value: str, unit: str = "mV") -> None:
        await _set_reading(hass, CELL, value, unit)

    async def soc(value: str) -> None:
        await _set_reading(hass, SOC, value)

    await voltage("2950")
    assert tracker.cell_low is True and tracker.low_cell_floor == 24
    assert tracker.soc_scale(now, 100, 10) == SocScale(24)
    await soc("26")
    for value, unit in (("unavailable", "mV"), ("2940", "A"), ("0", "mV")):
        await voltage(value, unit)
        assert tracker.cell_low is None and not tracker.floor_ready
        assert tracker.low_cell_floor == 24
        assert tracker.soc_scale(now, 100, 10) is None
    await async_write_stores(hass)

    hass, tracker = await setup(tmp_path, "26", "2940")
    assert tracker.cell_low is True and tracker.low_cell_floor == 24
    await voltage("3.1", "V")
    await soc("23")
    await voltage("2940")
    assert tracker.low_cell_floor == 24
    await voltage("3100")
    await soc("28")
    await voltage("2940")
    assert tracker.low_cell_floor == tracker.reported_empty == 28
    await soc("100")
    await voltage("3100")
    assert tracker.low_cell_floor == 28
    await soc("99.9")
    await soc("100")
    assert tracker.low_cell_floor == 0
    await async_write_stores(hass)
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

    async def report(entity: str, value: str, attributes: dict[str, str] | None = None):
        hass.states.async_set(entity, value, attributes, timestamp=now.timestamp())
        await hass.async_block_till_done()

    await report(POWER, "10", KW)
    await report(SOC, "99")
    for _ in range(6):
        now += timedelta(minutes=5)
        await report(POWER, "10", KW)
    await report(POWER, "0", KW)
    await report(CELL, "unavailable", {"unit_of_measurement": "mV"})
    await report(SOC, "100")
    assert tracker.last_full is None
    now += timedelta(seconds=5)
    await report(CELL, "3350", {"unit_of_measurement": "mV"})
    assert tracker.last_full == now
    # Without an earlier full charge, the top-off counts as two weeks of drift.
    assert tracker.top_off_hours(now + timedelta(days=14)) == pytest.approx(0.6)
    assert tracker.top_off_kwh(now + timedelta(days=7)) == pytest.approx(2.5)


@pytest.mark.asyncio
async def test_invalid_stored_floor_discards_history_and_uses_live_trip(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    hass = HomeAssistant(str(tmp_path))
    await entry_store(hass, ENTRY_ID, "full_charge").async_save(
        saved_state(
            last_full="2026-12-02T00:00:00+00:00",
            at_full=True,
            low_cell_floor=101,
            cell_trip_captured=True,
        )
    )

    _, tracker = await setup(tmp_path, "24", "2900")

    assert "Could not restore battery full-charge history" in caplog.text
    assert tracker.last_full is None
    assert tracker.cell_low is True and tracker.low_cell_floor == 24


@pytest.mark.asyncio
async def test_top_off_interpolates_between_typical_ages_from_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass, tracker = await setup(tmp_path, "98.8", power_source=POWER)

    async def report(entity: str, value: str, attributes: dict[str, str] | None = None):
        hass.states.async_set(entity, value, attributes, timestamp=now.timestamp())
        await hass.async_block_till_done()

    # The first uninterrupted top-off, crossing 98.8% to 99.1%, counts as two weeks.
    await report(POWER, "15", KW)
    await report(SOC, "99.1")
    for _ in range(24):
        now += timedelta(minutes=5)
        await report(POWER, "15", KW)
    await report(SOC, "100")
    assert tracker.last_full == now
    assert tracker.top_off_kwh(now) == 0.0

    # Five minutes after the full charge, almost none of the 30 kWh is missing again.
    assert tracker.top_off_kwh(now + timedelta(minutes=5)) == pytest.approx(
        30 * (5 / (14 * 24 * 60))
    )
    assert tracker.top_off_kwh(now + timedelta(days=7)) == pytest.approx(15.0)
    assert tracker.top_off_kwh(now + timedelta(days=20)) == pytest.approx(30.0)

    # A 5 kWh top-off after one week bends the curve through that point.
    now += timedelta(days=7)
    await report(SOC, "98")
    await report(POWER, "10", KW)
    await report(SOC, "99")
    for _ in range(6):
        now += timedelta(minutes=5)
        await report(POWER, "10", KW)
    await report(SOC, "100")
    for days, kwh in ((3.5, 2.5), (7, 5), (10.5, 17.5), (14, 30), (20, 30)):
        assert tracker.top_off_kwh(now + timedelta(days=days)) == pytest.approx(kwh)


@pytest.mark.asyncio
async def test_top_off_progress_survives_gaps_restart_and_discharge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    await entry_store(HomeAssistant(str(tmp_path)), ENTRY_ID, "full_charge").async_save(
        saved_state(
            last_full=(now - timedelta(days=14)).isoformat(),
            top_off_sessions=[(now.isoformat(), 14, 2, 30)],
        )
    )
    hass, tracker = await setup(tmp_path, "98", power_source=POWER)

    async def report(entity: str, value: str, attributes: dict[str, str] | None = None):
        hass.states.async_set(entity, value, attributes, timestamp=now.timestamp())
        await hass.async_block_till_done()

    def stored(reported: float, source: FullChargeTracker = tracker) -> float:
        scale = source.soc_scale(now, 100, 0)
        assert scale is not None
        return scale.to_stored(reported)

    assert tracker.top_off_kwh(now) == pytest.approx(30)
    assert stored(99) == pytest.approx(70)
    # The learned energy needs the capacity that turns it into a share of the battery.
    assert tracker.soc_scale(now, None, 0) is None

    # Power that starts after the battery reports 99% still counts as progress.
    await report(SOC, "99")
    now += timedelta(seconds=10)
    await report(POWER, "15", KW)
    for _ in range(12):
        now += timedelta(minutes=5)
        await report(POWER, "15", KW)
    assert stored(99) == pytest.approx(85)
    # A reading that creeps up before it stalls does not mean more was stored.
    await report(SOC, "99.9")
    assert stored(99.9) == pytest.approx(85)
    for _ in range(4):
        now += timedelta(minutes=5)
        await report(POWER, "15", KW)
    assert stored(99.9) == pytest.approx(90)

    # Neither a power nor an SOC dropout forgets the measured 20 kWh.
    await report(POWER, "unavailable")
    await report(SOC, "unavailable")
    await report(SOC, "99")
    assert stored(99) == pytest.approx(90)
    await async_write_stores(hass)
    # Nor does a restart, even one that the SOC sensor is not ready for.
    for initial in ("99", "unavailable"):
        later, restarted = await setup(tmp_path, initial, power_source=POWER)
        later.states.async_set(SOC, "99", timestamp=now.timestamp())
        await later.async_block_till_done()
        assert stored(99, restarted) == pytest.approx(90)

    # Discharging below 99% keeps the credit until the next confirmed full charge.
    now += timedelta(minutes=2)
    await report(SOC, "98")
    assert tracker.top_off_kwh(now) == pytest.approx(10)
    assert stored(99) == pytest.approx(90)
    await async_write_stores(hass)
    _, restarted = await setup(tmp_path, "98", power_source=POWER)
    assert restarted.top_off_kwh(now) == pytest.approx(10)
    await report(SOC, "100")
    assert tracker.top_off_kwh(now + timedelta(days=14)) == pytest.approx(30)


@pytest.mark.asyncio
async def test_early_full_charge_credit_learns_scheduled_costs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 6, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    # Data saved before costs were learned still restores.
    await entry_store(HomeAssistant(str(tmp_path)), ENTRY_ID, "full_charge").async_save(
        saved_state(last_full=(now - timedelta(days=3)).isoformat())
    )
    hass, tracker = await setup(tmp_path, "60")
    assert tracker.last_full == now - timedelta(days=3)
    # Too soon after a full charge, or without scheduled full charges.
    assert tracker.full_charge_credit(now, 14) is None
    assert tracker.full_charge_credit(now + timedelta(days=4), 0) is None
    # Without a measured cost, only a free early full charge is worth taking.
    assert tracker.full_charge_credit(now + timedelta(days=4), 14) == 0

    now += timedelta(days=11)
    deadline = tracker.async_maintenance_deadline(now, 14)
    assert deadline is not None
    assert tracker.full_charge_credit(now, 14) is None
    tracker.async_record_full_charge_cost(deadline, 1.6)
    # Later plans for the same deadline, or for another one, change nothing.
    tracker.async_record_full_charge_cost(deadline, 9.0)
    tracker.async_record_full_charge_cost(now, 5.0)
    now += timedelta(hours=1)
    await _set_reading(hass, SOC, "100")
    assert tracker.last_full == now
    assert tracker.full_charge_credit(now + timedelta(days=7), 14) == pytest.approx(0.8)
    assert tracker.full_charge_credit(now + timedelta(days=20), 14) == pytest.approx(
        1.6
    )
    await async_write_stores(hass)

    _, restarted = await setup(tmp_path, "60")
    assert restarted.full_charge_credit(now + timedelta(days=7), 14) == pytest.approx(
        0.8
    )
    # The median of recent costs ignores a single unusual full charge.
    for days, eur in ((14, 2.0), (28, 40.0), (42, None)):
        restarted.last_full = full = now + timedelta(days=days - 14)
        assert restarted.async_maintenance_deadline(full, 14) is None
        if eur is not None:
            deadline = restarted.async_maintenance_deadline(full + timedelta(14), 14)
            assert deadline is not None
            restarted.async_record_full_charge_cost(deadline, eur)
    assert restarted.full_charge_credit(now + timedelta(days=42), 14) == 2.0
