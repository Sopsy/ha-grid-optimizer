"""Verify calendar, price, and solar interval handling."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from custom_components.grid_optimizer.forecast import (
    PV_MAX_AGE,
    LiveAverage,
    Price,
    SolarForecast,
    Tariff,
    build_slots,
    number,
    price_intervals,
    timestamp,
)
from custom_components.grid_optimizer.load import QUARTER, LoadProfile
from custom_components.grid_optimizer.optimizer import Battery, optimize

ZONE = ZoneInfo("Europe/Tallinn")
TARIFF = Tariff(0.02, 0.01, 0.04, 0.02, 24, 0.03)
MORNING = datetime(2026, 12, 7, 10, tzinfo=UTC)


def test_number_parses_sensor_strings_and_numeric_objects() -> None:
    assert number(" -1.25 ") == -1.25
    assert number(Decimal("0.125")) == 0.125
    assert number(b"2") == 2
    with pytest.raises(TypeError):
        number(None)
    with pytest.raises(TypeError, match="Boolean"):
        number(True)


@pytest.mark.parametrize("value", ["NaN", "inf", float("-inf"), 10**400])
def test_number_rejects_nonfinite_values(value: object) -> None:
    with pytest.raises(ValueError, match="Not a finite number"):
        number(value)


def test_timestamp_rejects_missing_offsets_and_non_timestamps() -> None:
    with pytest.raises(ValueError, match="must include an offset"):
        timestamp("2026-12-07T07:00:00")
    with pytest.raises(ValueError, match="Expected a timestamp"):
        timestamp(cast("str | datetime", None))


@pytest.mark.parametrize(
    "value", ["not a time", "9999-12-31T24:00:00", "0001-01-01T00:00:00+05:00"]
)
def test_timestamp_rejects_unparseable_and_out_of_range_values(value: str) -> None:
    with pytest.raises(ValueError):
        timestamp(value)


def test_partial_slot_local_tariff_and_time_weighted_pv():
    start = timestamp("2026-12-07T07:00:00+02:00")
    now = start + timedelta(minutes=5)
    end = start + timedelta(minutes=15)
    solar = [(start, 4), (start + timedelta(minutes=10), 2)]
    load = {start: 1}
    (slot,) = build_slots(
        price_intervals([Price(start, end, 0.10)], ZONE, TARIFF, None),
        now,
        load,
        SolarForecast(solar, 5),
    )
    assert slot.start == now
    assert slot.hours == pytest.approx(1 / 6)
    assert slot.buy == pytest.approx((0.10 + 0.02 + 0.01 + 0.04) * 1.24)
    assert slot.sell == pytest.approx(0.07)
    assert slot.pv_kw == pytest.approx(3)
    (nonworkday,) = price_intervals([Price(start, end, 0.10)], ZONE, TARIFF, ())
    assert nonworkday.buy == pytest.approx((0.10 + 0.02 + 0.01 + 0.02) * 1.24)


@pytest.mark.parametrize(("vat_percent", "expected_charge_kw"), [(0, 5), (25, 0)])
def test_import_vat_can_make_grid_charging_for_export_unprofitable(
    vat_percent, expected_charge_kw
):
    later = MORNING + timedelta(hours=1)
    prices = price_intervals(
        [Price(MORNING, later, 0.10), Price(later, later + timedelta(hours=1), 0.14)],
        ZONE,
        Tariff(0, 0, 0, 0, vat_percent, 0.02),
        None,
    )
    load = {MORNING + i * QUARTER: 0 for i in range(8)}
    slots = build_slots(prices, MORNING, load, SolarForecast([], 5))
    battery = Battery(10, 0, 0, 0, 5, 5, 5, 5, 5, 1, 1, 0)
    charge, export = optimize(slots, battery).steps
    assert charge.grid_charge_kw == pytest.approx(expected_charge_kw)
    assert export.battery_export_kw == pytest.approx(expected_charge_kw)


def test_inverter_clipping_is_based_on_each_forecast_sample_not_the_slot_average():
    start = datetime(2026, 12, 7, tzinfo=UTC)
    end = start + timedelta(hours=1)
    solar = [(start, 6), (start + timedelta(minutes=30), 2)]
    prices = price_intervals([Price(start, end, -0.5)], ZONE, TARIFF, None)
    load = {start + i * QUARTER: 6 for i in range(4)}
    slots = build_slots(prices, start, load, SolarForecast(solar, 5))
    (step,) = optimize(slots, Battery(10, 100, 0, 100, 5, 5, 5, 5, 5, 1, 1, 0)).steps
    assert step.slot.pv_kw == pytest.approx(4)
    assert step.curtailed_pv_kw == pytest.approx(0.5)
    assert step.grid_import_kw == pytest.approx(2.5)


def test_repeated_dst_hour_preserves_real_delivery_duration_and_stops_at_gap():
    first = timestamp("2026-10-25T03:00:00+03:00")
    second = timestamp("2026-10-25T03:00:00+02:00")
    end = second + timedelta(hours=1)
    prices = price_intervals(
        [
            Price(first, second, 0.1),
            Price(second, end, 0.2),
            Price(end + timedelta(minutes=15), end + timedelta(minutes=30), 0.3),
        ],
        ZONE,
        TARIFF,
        None,
    )
    profile = LoadProfile(ZONE)
    profile.observe(first, 1)
    load = profile.forecast(first, end).load
    assert len(load) == 8
    solar = SolarForecast([], 5)
    slots = build_slots(prices, first, load, solar)
    assert [slot.hours for slot in slots] == [1, 1]
    assert slots[-1].end == end
    assert build_slots(prices, end, load, solar) == ()
    assert timestamp("2026-10-25", ZONE) == datetime(2026, 10, 24, 21, tzinfo=UTC)


def test_applies_load_forecast_to_partial_hour_and_next_quarter():
    start = datetime(2026, 12, 7, 6, tzinfo=UTC)
    hourly_end = start + timedelta(hours=1)
    prices = price_intervals(
        [Price(start, hourly_end, 0.1), Price(hourly_end, hourly_end + QUARTER, 0.2)],
        ZONE,
        TARIFF,
        None,
    )
    load = {start + i * QUARTER: i + 1 for i in range(5)}
    now = start + timedelta(minutes=10)
    current, following = build_slots(prices, now, load, SolarForecast([], 5))
    assert current.load_kw == pytest.approx((5 * 1 + 15 * (2 + 3 + 4)) / 50)
    assert following.load_kw == 5


@pytest.mark.parametrize(
    ("readings", "expected"),
    [
        ([(-60, 8), (0, 4), (90, 2)], [(2, 0.5), (1, 0), (1, 0)]),
        ([(30, 4), (90, 8), (15, 2), (90, 2)], [(2, 0.5), (3, 0.5), (1, 0)]),
    ],
    ids=["ordered", "out-of-order-with-duplicate"],
)
def test_solar_spans_expire_and_skip_gaps(readings, expected):
    hour = timedelta(hours=1)
    prices = price_intervals(
        [Price(MORNING + i * hour, MORNING + (i + 1) * hour, 0.1) for i in range(3)],
        ZONE,
        TARIFF,
        None,
    )
    load = {MORNING + i * QUARTER: 1 for i in range(12)}
    solar = SolarForecast(
        [(MORNING + timedelta(minutes=offset), kw) for offset, kw in readings], 3
    )
    slots = build_slots(prices, MORNING + 2 * QUARTER, load, solar, live_pv_kw=0)
    assert len(slots) == len(expected)
    for slot, (pv, clipping) in zip(slots, expected, strict=True):
        assert slot.pv_kw == pytest.approx(pv)
        assert slot.pv_clipping_kw == pytest.approx(clipping)


def test_solar_sample_near_the_latest_representable_time_does_not_overflow():
    late = datetime.max.replace(tzinfo=UTC) - timedelta(minutes=30)
    solar = SolarForecast([(MORNING, 2), (late, 4)], 5)
    assert solar.power(MORNING, MORNING + timedelta(hours=2)) == (1, 0)


def test_live_solar_weights_time_not_number_of_reports():
    start = MORNING
    meter = LiveAverage(timedelta(minutes=1), PV_MAX_AGE)
    meter.observe(start, 1, None)
    meter.observe(start + timedelta(seconds=40), 4, start)
    meter.observe(start + timedelta(seconds=55), 0, start + timedelta(seconds=40))
    assert meter.average(start + timedelta(seconds=59), start) is None
    assert meter.average(start + timedelta(seconds=60), start) == pytest.approx(
        100 / 60
    )
    assert meter.average(start + timedelta(seconds=100), start) == 1


def test_live_solar_restarts_after_invalid_or_stale_data():
    start = MORNING
    meter = LiveAverage(timedelta(minutes=1), PV_MAX_AGE)
    meter.observe(start, 2, None)
    invalid = start + timedelta(seconds=30)
    meter.observe(invalid, None, start)
    meter.observe(invalid, 0, invalid)
    assert meter.average(start + timedelta(minutes=1), invalid) is None
    assert meter.average(invalid + timedelta(minutes=1), invalid) == 0
    after_gap = invalid + timedelta(minutes=3)
    meter.observe(after_gap, 3, invalid)
    assert meter.average(after_gap, after_gap) is None
    assert meter.average(after_gap + timedelta(minutes=1), after_gap) == 3
    stale = after_gap + timedelta(minutes=3)
    assert meter.average(stale, after_gap) is None
    assert meter.average(stale, None) is None


def test_live_average_excludes_gaps_and_changes_after_the_completed_quarter():
    start = MORNING
    meter = LiveAverage(retention=2 * QUARTER, max_age=timedelta(minutes=10))
    midpoint, end = start + timedelta(minutes=5), start + QUARTER
    meter.observe(start, 300, None)
    meter.observe(midpoint, 600, start)
    meter.observe(end, None, midpoint)
    assert meter.average(end, end, QUARTER) == 500

    next_reading = end + timedelta(minutes=1)
    meter.observe(next_reading, 800, end)
    recovery = end + QUARTER
    meter.observe(recovery, 800, next_reading)
    assert meter.average(recovery, recovery, QUARTER) is None
    assert meter.average(end, recovery, QUARTER) == 500


def test_live_solar_can_change_dispatch_but_keeps_future_helios_forecast():
    start = MORNING
    boundary = start + QUARTER
    end = boundary + QUARTER
    now = boundary - timedelta(minutes=5)
    prices = price_intervals(
        [Price(start, boundary, 0.20), Price(boundary, end, 0.10)], ZONE, TARIFF, None
    )
    load = {start: 3, boundary: 3}
    solar = SolarForecast([(start, 4), (boundary, 2)], 5)
    battery = Battery(10, 100, 0, 0, 5, 5, 5, 5, 0, 1, 1, 0)
    original = build_slots(prices, now, load, solar)
    corrected = build_slots(prices, now, load, solar, live_pv_kw=1)
    assert original[0].pv_kw == 4
    assert corrected[0].pv_kw == 1
    assert corrected[1] == original[1]
    assert optimize(original, battery).steps[0].discharge_kw == 0
    assert optimize(corrected, battery).steps[0].discharge_kw == pytest.approx(2)
    assert build_slots(prices, now, load, solar, live_pv_kw=0)[0].pv_kw == 0
