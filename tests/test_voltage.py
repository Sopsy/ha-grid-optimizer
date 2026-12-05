"""Test LFP voltage knee learning and the SOC drift that the knees reveal."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util
from homeassistant.util.signal_type import SignalType

from custom_components.grid_optimizer.full_charge import FullChargeTracker
from custom_components.grid_optimizer.optimizer import SocScale
from custom_components.grid_optimizer.storage import entry_store
from custom_components.grid_optimizer.voltage import (
    BatteryState,
    VoltageCalibrator,
    VoltageProfile,
)
from tests.common import ENTRY_ID, async_write_stores, config_entry

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
LATER = NOW + timedelta(days=14)
STEADY = timedelta(minutes=10)
SIGNAL: SignalType[()] = SignalType("drift")
SENSORS = {
    "soc": ("sensor.battery_soc", "%"),
    "battery_power": ("sensor.battery_power", "kW"),
    "battery_voltage": ("sensor.battery_voltage", "V"),
    "min_cell_voltage": ("sensor.min_cell_voltage", "V"),
    "max_cell_voltage": ("sensor.max_cell_voltage", "V"),
}
# Reported SOC, then pack, lowest-cell, and highest-cell volts of 200 LFP cells at rest.
REST_CURVE = (
    (5, 615.0, 3.05, 3.09),
    (10, 636.0, 3.16, 3.19),
    (15, 648.0, 3.23, 3.25),
    (30, 657.0, 3.28, 3.29),
    (50, 660.4, 3.30, 3.31),
    (55, 660.0, 3.30, 3.31),  # A hysteresis dip that the fitted curve smooths out.
    (80, 664.0, 3.32, 3.33),
    (95, 673.0, 3.36, 3.38),
    (98, 688.0, 3.43, 3.45),
    (100, 702.0, 3.50, 3.53),
)


def learned(pack_scale: float = 1.0) -> VoltageProfile:
    """Return a profile that rested at every curve point right after a full charge."""
    profile = VoltageProfile(100, 2.95)
    for soc, pack, low, high in REST_CURVE:
        assert profile.observe(NOW, soc, 0.0, True, pack * pack_scale, low, high)
    return profile


def read(
    profile: VoltageProfile,
    soc: float,
    pack: float | None,
    low: float | None = None,
    high: float | None = None,
    kw: float = 0.0,
    at: datetime = LATER,
) -> bool:
    """Feed a reading that holds steady, long after the last full charge."""
    profile.observe(at, soc, kw, False, pack, low, high)
    return profile.observe(at + STEADY, soc, kw, False, pack, low, high)


def entry(*missing: str, capacity: float = 100) -> ConfigEntry:
    data: dict[str, object] = {"capacity": capacity, "low_cell_voltage": 2.95}
    data.update(
        (key, entity) for key, (entity, _) in SENSORS.items() if key not in missing
    )
    return config_entry(data, entry_id=ENTRY_ID)


async def report(hass: HomeAssistant, at: datetime, **readings: float) -> None:
    """Publish battery readings that share one timestamp."""
    for key, value in readings.items():
        entity, unit = SENSORS[key]
        hass.states.async_set(
            entity, str(value), {"unit_of_measurement": unit}, timestamp=at.timestamp()
        )
    await hass.async_block_till_done()


@pytest.mark.parametrize("scale", [1.0, 16 / 200], ids=["660 V stack", "53 V pack"])
def test_lower_knee_raises_the_empty_floor_before_the_cell_cutoff(scale: float) -> None:
    profile = learned(scale)
    # A plateau voltage says nothing about SOC, however far the BMS has drifted.
    assert not read(profile, 50, 660.0 * scale, 3.30, 3.31)
    assert profile.empty_floor == 0

    # The BMS still reports 50% at a voltage last seen below 8%.
    assert read(profile, 50, 626.0 * scale, 3.11, 3.14)
    assert profile.empty_floor == pytest.approx(45.9, abs=0.1)
    assert SocScale(profile.empty_floor).to_stored(50) == pytest.approx(7.6, abs=0.1)
    # Until the next full charge, later readings can only raise the floor.
    assert not read(profile, 30, 626.0 * scale, 3.11, 3.14)
    assert read(profile, 60, 626.0 * scale, 3.11, 3.14)
    assert profile.empty_floor == pytest.approx(56.7, abs=0.1)


def test_each_voltage_sensor_locates_the_lower_knee_on_its_own() -> None:
    # The weakest cell is empty at the configured cutoff voltage.
    profile = learned()
    assert read(profile, 50, None, 3.11, 3.14)
    assert profile.empty_floor == pytest.approx(45.8, abs=0.1)
    # The pack extends its learned slope below the lowest voltage it has seen.
    profile = learned()
    assert read(profile, 50, 605.0)
    assert profile.empty_floor == pytest.approx(48.7, abs=0.1)
    # A cell below its cutoff is empty, whatever the BMS reports.
    profile = learned()
    assert read(profile, 40, None, 2.90, 2.95)
    assert profile.empty_floor == 40
    # A cell pair sampled at different moments is not trusted.
    assert not read(learned(), 50, None, 3.11, 3.05)


def test_upper_knee_anchors_a_bms_that_reads_low() -> None:
    profile = learned()
    # One runaway cell lifts the pack voltage without the pack being full.
    assert not read(profile, 82, 688.0, 3.34, 3.58)
    assert profile.upper_anchor is None

    assert read(profile, 82, 688.0, 3.43, 3.45)
    assert profile.upper_anchor == (82, pytest.approx(98))
    assert profile.calibrate(SocScale(), 82, 10).to_stored(82) == pytest.approx(98)
    # Jitter keeps the anchor, and a clear change moves it.
    assert not read(profile, 82.5, 689.0, 3.43, 3.45)
    assert read(profile, 84, 688.0, 3.43, 3.45)
    assert profile.upper_anchor == (84, pytest.approx(98))
    # A low-cell floor above the anchor contradicts it.
    assert profile.calibrate(SocScale(90), 84, 10) == SocScale(90)

    # Evidence from the other knee replaces the anchor, and the other way around.
    assert read(profile, 50, 626.0)
    assert profile.empty_floor > 45 and profile.upper_anchor is None
    assert read(profile, 82, None, 3.43, 3.45)
    assert profile.empty_floor == 0 and profile.upper_anchor == (82, pytest.approx(98))
    # A voltage above every learned one means the pack is as good as full.
    assert read(profile, 82, 710.0)
    assert profile.upper_anchor == (82, 99.5)


def test_surface_voltage_after_charging_is_not_the_upper_knee() -> None:
    profile = learned()

    def knee(minutes: int, soc: float | None = 82, kw: float = 0.0) -> bool:
        at = LATER + timedelta(minutes=minutes)
        return profile.observe(at, soc, kw, False, 688.0, 3.43, 3.45)

    # Charging lifts the voltage for a while without the pack being nearly full.
    for minutes, soc, kw in ((0, 82, 4.0), (10, 82, 0.0), (29, 99, 0.0)):
        assert not knee(minutes, soc, kw)
        assert profile.calibrate(SocScale(), soc, 10) == SocScale()
    assert not knee(30)
    assert knee(40)
    assert profile.upper_anchor == (82, pytest.approx(98))
    # A gap in the readings may have hidden a charge.
    assert not knee(41, soc=None)
    assert not knee(42, soc=86)
    assert not knee(71, soc=86)


def test_drift_needs_a_steady_reading() -> None:
    profile = learned()

    def knee(minutes: float, pack: float = 626.0, soc: float | None = 50) -> bool:
        at = LATER + timedelta(minutes=minutes)
        return profile.observe(at, soc, 0.0, False, pack, None, None)

    # One odd sample must not shift the scale until the next full charge.
    assert not knee(0)
    assert not knee(9)
    # Neither do samples around a plateau reading, a full charge, or a gap in readings.
    assert not knee(9.5, pack=660.0)
    assert not knee(12)
    profile.observe(LATER + timedelta(minutes=13), 50, 0.0, True, 660.4, None, None)
    assert not knee(22)
    assert not knee(23, soc=None)
    assert not knee(24)
    assert not knee(33)
    # Of ten steady minutes, the reading that disagrees least with the BMS counts.
    assert knee(34, pack=500.0)
    assert profile.empty_floor == pytest.approx(45.9, abs=0.1)
    for minutes, pack in ((35, 500.0), (36, 626.0), (45, 500.0)):
        assert not knee(minutes, pack)
    assert profile.empty_floor == pytest.approx(45.9, abs=0.1)


def test_voltage_at_a_reported_99_percent_replaces_the_learned_top_off() -> None:
    profile = learned()
    learned_30_kwh = SocScale().with_top_off(100, 30)
    # In the upper knee, little of the learned 30 kWh is missing this time.
    assert not read(profile, 99, 688.0, 3.43, 3.45)
    assert profile.calibrate(learned_30_kwh, 99, 10).to_stored(99) == pytest.approx(98)
    assert profile.calibrate(SocScale(99), 99, 10) == SocScale(99)

    # On the plateau, more than a nominal 1% is missing.
    assert not read(profile, 99, 661.0, 3.31, 3.32)
    capped = profile.calibrate(SocScale(), 99, 10)
    assert capped.to_stored(99) == pytest.approx(88.8, abs=0.1)
    assert profile.calibrate(learned_30_kwh, 99, 10) == learned_30_kwh
    assert profile.calibrate(SocScale(), 98, 10) == SocScale()


def test_load_sag_is_learned_from_power_steps_on_the_plateau() -> None:
    profile = VoltageProfile(100, 2.95)
    at = NOW
    steps = ((0.0, 664.0, 3.32), (15.0, 669.6, 3.348), (-15.0, 658.3, 3.292))
    for kw, pack, low in steps:
        at += timedelta(seconds=30)
        profile.observe(at, 80, kw, True, pack, low, low + 0.01)
    sag = profile.pack.sag
    assert sag == pytest.approx(0.374, abs=0.001)
    assert profile.min_cell.sag == pytest.approx(0.00187, abs=1e-5)
    # The sag is removed before a voltage is learned.
    assert profile.pack.bins[80] == pytest.approx(664, abs=0.1)

    for seconds, soc, kw, pack in (
        (30, 80, 0.0, 655.0),  # The voltage fell when the discharge stopped.
        (30, 80, 1.5, 655.5),  # The power step is too small.
        (121, 80, 15.0, 661.0),  # The step took too long.
        (30, 80, -15.0, 600.0),  # No healthy pack sags this much.
        (30, 95, 0.0, 673.0),  # Off the plateau, SOC moves the voltage as well.
        (30, 95, 15.0, 690.0),
    ):
        at += timedelta(seconds=seconds)
        profile.observe(at, soc, kw, True, pack, None, None)
        assert profile.pack.sag == sag


def test_learned_sag_is_removed_from_loaded_readings() -> None:
    profile = learned()
    profile.pack.sag = 0.374
    # A loaded plateau reading is no knee, and a knee is found under the same load.
    assert not read(profile, 50, 660.2 - 25 * 0.374, kw=-25)
    assert read(profile, 50, 626.0 - 25 * 0.374, kw=-25)
    assert profile.empty_floor == pytest.approx(45.9, abs=0.1)
    # Too high a load, or one with unknown sag, hides the rest voltage.
    assert not read(profile, 60, 600.0, kw=-31)
    assert not read(learned(), 50, 620.0, kw=-6)
    assert read(learned(), 50, 626.0, kw=-5)


def test_knees_need_a_learned_plateau_with_steep_ends() -> None:
    plateau_only = VoltageProfile(100, 2.95)
    for soc, pack, low, high in REST_CURVE[3:7]:
        plateau_only.observe(NOW, soc, 0.0, True, pack, low, high)
    two_bins = VoltageProfile(100, 2.95)
    for soc, pack, low, high in REST_CURVE[4:6]:
        two_bins.observe(NOW, soc, 0.0, True, pack, low, high)
    for profile in (plateau_only, two_bins, VoltageProfile(100, 2.95)):
        assert not read(profile, 50, 626.0, 3.11, 3.14)
        assert not read(profile, 99, 688.0, 3.43, 3.45)
        assert profile.calibrate(SocScale(), 99, 10) == SocScale()

    # Without the adjacent end of the plateau, its voltage would pass for the knee.
    upper_half, lower_half = VoltageProfile(100, 2.95), VoltageProfile(100, 2.95)
    for soc, pack, low, high in REST_CURVE:
        if soc != 30:
            upper_half.observe(NOW, soc, 0.0, True, pack, low, high)
        if soc != 80:
            lower_half.observe(NOW, soc, 0.0, True, pack, low, high)
    assert not read(upper_half, 50, 654.0)
    assert read(upper_half, 82, 688.0)
    assert not read(lower_half, 82, 667.0)
    assert read(lower_half, 50, 626.0)
    upper_half.observe(NOW, 30, 0.0, True, 657.0, 3.28, 3.29)
    assert read(upper_half, 50, 626.0)

    profile = learned()
    for soc, kw in ((None, 0.0), (50, None)):
        assert not profile.observe(NOW, soc, kw, False, 626.0, 3.11, 3.14)
    # An unbalanced pack teaches the plateau but not the upper knee.
    assert profile.observe(NOW, 70, 0.0, True, 662.0, 3.20, 3.40)
    assert not profile.observe(NOW, 96, 0.0, True, 690.0, 3.36, 3.60)
    assert 70 in profile.pack.bins and 96 not in profile.pack.bins


@pytest.mark.asyncio
async def test_calibrator_learns_only_while_the_reported_soc_is_accurate(
    tmp_path: Path,
) -> None:
    hass = HomeAssistant(str(tmp_path))
    await report(
        hass, NOW, battery_voltage=664, min_cell_voltage=3.32, max_cell_voltage=3.33
    )
    battery = BatteryState(80, 0.0, NOW, 0.0)
    calibrator = VoltageCalibrator(hass, entry(), lambda _at: battery, SIGNAL)
    await calibrator.async_setup()
    assert calibrator.profile.pack.bins == {80: pytest.approx(664)}
    assert calibrator.profile.min_cell.bins == {80: pytest.approx(3.32)}

    for state, learns in (
        (BatteryState(81, 0.0, NOW - timedelta(days=2), 0.0), True),
        (BatteryState(82, 0.0, None, 0.0), False),
        (BatteryState(83, 0.0, NOW - timedelta(days=2, seconds=1), 0.0), False),
        (BatteryState(84, 0.0, NOW + timedelta(seconds=1), 0.0), False),
        (BatteryState(85, 0.0, NOW, 24.0), False),
    ):
        battery = state
        calibrator.observe(NOW)
        assert (state.soc in calibrator.profile.pack.bins) == learns

    # A voltage that was last reported over five minutes ago may be out of date.
    battery = BatteryState(86, 0.0, NOW, 0.0)
    calibrator.observe(NOW + timedelta(minutes=5, seconds=1))
    assert 86 not in calibrator.profile.pack.bins
    calibrator.observe(NOW + timedelta(minutes=5))
    assert 86 in calibrator.profile.pack.bins


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing", [("battery_power",), ("battery_voltage", "min_cell_voltage")]
)
async def test_calibrator_needs_battery_power_and_a_pack_or_lowest_cell_voltage(
    tmp_path: Path, missing: tuple[str, ...]
) -> None:
    hass = HomeAssistant(str(tmp_path))
    await report(
        hass, NOW, battery_voltage=664, min_cell_voltage=3.32, max_cell_voltage=3.33
    )
    calibrator = VoltageCalibrator(
        hass, entry(*missing), lambda _at: BatteryState(80, 0.0, NOW, 0.0), SIGNAL
    )
    await calibrator.async_setup()
    calibrator.observe(NOW)
    assert not calibrator.profile.pack.bins and not calibrator.profile.min_cell.bins


@pytest.mark.asyncio
async def test_calibrator_signals_drift_and_restores_it_for_the_same_battery(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    drifted = BatteryState(50, 0.0, NOW - timedelta(days=14), 0.0)

    async def start(config: ConfigEntry) -> tuple[HomeAssistant, VoltageCalibrator]:
        hass = HomeAssistant(str(tmp_path))
        calibrator = VoltageCalibrator(hass, config, lambda _at: drifted, SIGNAL)
        await calibrator.async_setup()
        return hass, calibrator

    hass, calibrator = await start(entry())
    calibrator.profile = profile = learned()
    profile.pack.sag = 0.374
    curves = profile.pack.storage(), profile.min_cell.storage()
    signals: list[None] = []
    async_dispatcher_connect(hass, SIGNAL, lambda: signals.append(None))
    for minutes in (0, 10, 11):
        await report(hass, NOW + timedelta(minutes=minutes), battery_voltage=626)
    assert len(signals) == 1
    assert profile.empty_floor == pytest.approx(45.9, abs=0.1)
    await async_write_stores(hass)

    hass, restored = await start(entry())
    assert (restored.profile.pack.storage(), restored.profile.min_cell.storage()) == (
        curves
    )
    assert restored.profile.empty_floor == profile.empty_floor
    # After a restart, any surface voltage from charging gets time to fade first.
    for minutes in (0, 30):
        await report(hass, NOW + timedelta(minutes=minutes), battery_voltage=688)
        assert restored.profile.upper_anchor is None
    await report(hass, NOW + timedelta(minutes=40), battery_voltage=688)
    assert restored.profile.upper_anchor == (50, pytest.approx(98))
    await async_write_stores(hass)
    hass, restored = await start(entry())
    assert restored.profile.upper_anchor == (50, pytest.approx(98))

    # A full charge clears the drift but keeps the learned curves.
    restored.reset()
    await async_write_stores(hass)
    hass, restored = await start(entry())
    assert restored.profile.pack.storage() == curves[0]
    assert restored.profile.empty_floor == 0 and restored.profile.upper_anchor is None

    _, resized = await start(entry(capacity=50))
    assert not resized.profile.pack.bins
    store = entry_store(hass, ENTRY_ID, "voltage")
    await store.async_save({**await store.async_load(), "empty_floor": 99})
    _, invalid = await start(entry())
    assert not invalid.profile.pack.bins
    assert "Could not restore battery voltage calibration" in caplog.text


@pytest.mark.asyncio
async def test_tracker_applies_voltage_drift_until_the_next_full_charge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    hass = HomeAssistant(str(tmp_path))
    await report(hass, NOW, soc=50, battery_power=0, battery_voltage=660)
    await report(hass, NOW, min_cell_voltage=3.30, max_cell_voltage=3.31)
    tracker = FullChargeTracker(hass, entry())
    await tracker.async_setup()
    # Without a confirmed full charge, the reported SOC teaches nothing.
    assert not tracker.voltage.profile.pack.bins
    tracker.voltage.profile = profile = learned()

    # The knee must hold while both the voltage and the power keep being reported.
    for minutes in (0, 5):
        at = NOW + timedelta(minutes=minutes)
        await report(hass, at, battery_voltage=626, battery_power=0)
        assert tracker.reported_empty == 0
    later = NOW + STEADY
    await report(hass, later, battery_voltage=626, battery_power=0)
    assert tracker.reported_empty == pytest.approx(45.9, abs=0.1)
    scale = tracker.soc_scale(later, 100, 10)
    assert scale is not None
    assert scale.discharge_floor(10) == pytest.approx(51.3, abs=0.1)

    await report(hass, later, battery_voltage=661, soc=99)
    scale = tracker.soc_scale(later, 100, 10)
    assert scale is not None
    assert scale.to_stored(99) == pytest.approx(88.8, abs=0.1)

    await report(hass, later, battery_voltage=702, soc=100)
    assert tracker.last_full == NOW
    assert tracker.reported_empty == 0 and profile.upper_anchor is None
    assert tracker.soc_scale(later, 100, 10) == SocScale()
    # The voltage at a confirmed 100% is learned again.
    assert profile.pack.bins[100] == pytest.approx(702)
