"""Check daily and monthly savings against known meter and price records."""

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from custom_components.grid_optimizer.forecast import PricedInterval
from custom_components.grid_optimizer.load import QUARTER, QuarterEnergy
from custom_components.grid_optimizer.meter import energy_kwh
from custom_components.grid_optimizer.savings import SavingsTracker
from custom_components.grid_optimizer.storage import entry_store

START = datetime(2026, 12, 1, 12, 30, tzinfo=UTC)
IMPORT = "sensor.grid_import"
EXPORT = "sensor.grid_export"


def make_entry(
    import_meter: str = IMPORT, *, invert_load: bool = False
) -> ConfigEntry[None]:
    return ConfigEntry(
        entry_id="optimizer",
        domain="grid_optimizer",
        title="Grid Optimizer",
        source="user",
        data={
            "grid_import_energy": import_meter,
            "grid_export_energy": EXPORT,
            "load": "sensor.house_power",
            "invert_load": invert_load,
            "nordpool_entry": "nordpool",
            "area": "EE",
        },
        options={},
        unique_id=None,
        version=1,
        minor_version=1,
        discovery_keys={},
        subentries_data=None,
    )


def test_cumulative_meter_prorates_crossing_a_boundary_and_drops_partial_data() -> None:
    meter = QuarterEnergy()
    assert meter.observe(START, 100) == []
    assert meter.observe(START + timedelta(minutes=10), 101) == []
    assert dict(meter.observe(START + timedelta(minutes=20), 103)) == pytest.approx(
        {START.timestamp(): 2}
    )
    assert meter.observe(START + timedelta(minutes=22), 0) == []  # Counter reset.
    assert meter.observe(START + 2 * QUARTER, 1) == []
    assert meter.observe(START + 3 * QUARTER, None) == []
    assert meter.observe(START + 4 * QUARTER, 5) == []
    assert meter.observe(START + 6 * QUARTER, 11) == []  # Unobserved gap.
    assert meter.observe(START + 7 * QUARTER, 11) == [
        ((START + 6 * QUARTER).timestamp(), 0)
    ]


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        ("3000", "Wh", 3),
        ("0", "kWh", 0),
        ("-1", "kWh", None),
        ("2", "kW", None),
        ("unknown", "kWh", None),
        ("inf", "kWh", None),
        (None, None, None),
    ],
)
def test_energy_units_and_invalid_readings(value, unit, expected) -> None:
    state = State(IMPORT, value, {"unit_of_measurement": unit}) if value else None
    assert energy_kwh(state) == expected


@pytest.mark.asyncio
async def test_savings_settle_quarters_and_reset_at_local_day_and_month_boundaries(
    tmp_path,
) -> None:
    hass = HomeAssistant(str(tmp_path))
    await hass.config.async_set_time_zone("Europe/Tallinn")
    zone = dt_util.get_default_time_zone()
    # A stale cumulative reading from hours before startup must use its own last_reported
    # timestamp rather than bridging a multi-hour offline gap into the first quarter.
    stale_at = START - timedelta(hours=2)
    for entity, value in ((IMPORT, 50), (EXPORT, 150)):
        hass.states.async_set(
            entity,
            str(value),
            {"unit_of_measurement": "kWh"},
            timestamp=stale_at.timestamp(),
        )
    entry = make_entry()
    tracker = SavingsTracker(hass, entry)
    await tracker.async_load()

    def record(at, imported, exported):
        for entity, value in ((IMPORT, imported), (EXPORT, exported)):
            hass.states.async_set(
                entity,
                str(value),
                {"unit_of_measurement": "kWh"},
                timestamp=at.timestamp(),
            )

    end = START + QUARTER
    prices = (
        PricedInterval(START, end, 0.2, 0.3, 0.4, 0.1),
        PricedInterval(end, end + QUARTER, -0.2, -0.1, -0.1, -0.3),
    )
    record(START, 100, 200)
    samples = [(at.timestamp(), 2.0, True, None, None, None) for at in (START, end)]
    # The first update in this quarter can run before its final meter report.
    await hass.async_block_till_done()
    tracker.async_update(end, samples, prices)
    assert tracker.daily.total == 0.0
    assert tracker.daily.covered_hours == 0.0
    assert tracker.monthly.total == 0.0
    assert tracker.monthly.covered_hours == 0.0

    record(end, 100.25, 200.5)
    record(end + QUARTER, 100.25, 201)
    await hass.async_block_till_done()
    # Late reports must settle without advancing the clock or counting future data.
    tracker.async_update(end, samples, prices)
    assert tracker.daily.total == pytest.approx(0.15)
    assert tracker.daily.covered_hours == 0.25
    assert tracker.daily.period_start == datetime(2026, 12, 1, tzinfo=zone)
    daily = tracker.daily
    tracker.async_update(end, samples, prices)
    assert tracker.daily is daily

    # Missing meter readings immediately mark savings unknown until the meter recovers.
    hass.states.async_set(IMPORT, STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    assert tracker.daily.total is None
    assert tracker.monthly.total is None
    hass.states.async_set(
        IMPORT, "100.25", {"unit_of_measurement": "kWh"}, timestamp=end.timestamp()
    )
    await hass.async_block_till_done()
    assert tracker.daily.total == pytest.approx(0.15)

    # Previously known prices can settle quarters if refresh fails.
    tracker.async_update(end + QUARTER, samples, ())
    assert tracker.daily.total == pytest.approx(-0.05)
    assert tracker.daily.covered_hours == 0.5
    assert tracker.monthly == tracker.daily
    # Neither unpriced readings nor the same readings twice count.
    record(end + 2 * QUARTER, 101, 201)
    await hass.async_block_till_done()
    samples.append(((end + QUARTER).timestamp(), 2.0, True, None, None, None))
    tracker.async_update(end + 2 * QUARTER, samples, ())
    assert tracker.daily.total == pytest.approx(-0.05)

    # Local midnight in Tallinn is 22:00 UTC, not 00:00 UTC.
    before_midnight = datetime(2026, 12, 1, 21, 45, tzinfo=UTC)
    local_midnight = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
    record(before_midnight, 101, 201)
    await hass.async_block_till_done()
    tracker.async_update(
        before_midnight,
        samples,
        (PricedInterval(before_midnight, local_midnight, 0.2, 0.3, 0.4, 0.1),),
    )
    assert tracker.daily.total == pytest.approx(-0.05)

    # At local midnight, daily resets to 0 EUR while monthly keeps December's total.
    samples.append((before_midnight.timestamp(), 2.0, True, None, None, None))
    tracker.async_update(local_midnight, samples, ())
    assert tracker.daily.total == 0.0
    assert tracker.daily.covered_hours == 0.0
    assert tracker.daily.period_start == datetime(2026, 12, 2, tzinfo=zone)
    assert tracker.monthly.total == pytest.approx(-0.05)
    assert tracker.monthly.covered_hours == 0.5

    # A late 00:00 report for 23:45–00:00 settles into monthly without affecting today's daily.
    record(local_midnight, 101.25, 201)
    await hass.async_block_till_done()
    tracker.async_update(local_midnight, samples, ())
    assert tracker.daily.total == 0.0
    assert tracker.daily.covered_hours == 0.0
    assert tracker.monthly.total == pytest.approx(0.05)
    assert tracker.monthly.covered_hours == 0.75

    # Day 31 of a 31-day month still retains the first day's quarters.
    dec_31_evening = datetime(2026, 12, 31, 21, 45, tzinfo=UTC)
    tracker.async_update(dec_31_evening, samples, ())
    assert tracker.daily.total == 0.0
    assert tracker.monthly.total == pytest.approx(0.05)
    assert tracker.monthly.covered_hours == 0.75

    # Midnight on the 1st of the new month resets both daily and monthly to 0 EUR.
    jan_1_midnight = datetime(2026, 12, 31, 22, 0, tzinfo=UTC)
    tracker.async_update(jan_1_midnight, samples, ())
    assert tracker.daily.total == 0.0
    assert tracker.daily.covered_hours == 0.0
    assert tracker.daily.period_start == datetime(2027, 1, 1, tzinfo=zone)
    assert tracker.monthly.total == 0.0
    assert tracker.monthly.covered_hours == 0.0
    assert tracker.monthly.period_start == datetime(2027, 1, 1, tzinfo=zone)

    # Zero-quarter periods still report 0 EUR after reload when meters are ready.
    await tracker._store.async_flush()
    reloaded = SavingsTracker(hass, entry)
    await reloaded.async_load()
    reloaded.async_update(jan_1_midnight + timedelta(minutes=5), [], ())
    assert reloaded.daily.total == 0.0
    assert reloaded.monthly.total == 0.0
    await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_changed_sources_or_corrupt_history_do_not_produce_savings(
    tmp_path, caplog
):
    hass = HomeAssistant(str(tmp_path))
    for entity in (IMPORT, EXPORT, "sensor.replacement"):
        hass.states.async_set(entity, "10", {"unit_of_measurement": "kWh"})
    store = entry_store(hass, "optimizer", "savings")
    entry = make_entry()
    sources = [
        *(
            entry.data[key]
            for key in (
                "grid_import_energy",
                "grid_export_energy",
                "load",
                "nordpool_entry",
                "area",
            )
        ),
        False,
    ]
    await store.async_save(
        {"sources": sources, "quarters": [(START.timestamp(), (1, 0, 0))]}
    )
    changed = SavingsTracker(hass, make_entry("sensor.replacement"))
    await changed.async_load()
    changed.async_update(START + QUARTER, [], [])
    assert changed.daily.total == 0.0
    assert changed.daily.covered_hours == 0.0
    assert changed.monthly.total == 0.0
    assert changed.monthly.covered_hours == 0.0

    inverted = SavingsTracker(hass, make_entry(invert_load=True))
    await inverted.async_load()
    inverted.async_update(START + QUARTER, [], [])
    assert inverted.daily.total == 0.0
    assert inverted.daily.covered_hours == 0.0

    await store.async_save(
        {"sources": sources, "quarters": [(START.timestamp(), ("bad", 0, 0))]}
    )
    broken = SavingsTracker(hass, entry)
    await broken.async_load()
    broken.async_update(START + QUARTER, [], [])
    assert broken.daily.total == 0.0
    assert broken.daily.covered_hours == 0.0
    assert "Could not restore grid savings history" in caplog.text

    hass.states.async_remove(IMPORT)
    unready = SavingsTracker(hass, entry)
    await unready.async_load()
    unready.async_update(START + QUARTER, [], [])
    assert unready.daily.total is None
    assert unready.monthly.total is None
    await hass.async_stop(force=True)
