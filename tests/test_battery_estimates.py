"""Check the battery duration estimates against known energy balances."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from math import log

import pytest

from custom_components.grid_optimizer.battery_estimates import (
    backup_runtime,
    time_to_full,
)
from custom_components.grid_optimizer.forecast import SolarForecast
from custom_components.grid_optimizer.load import QUARTER
from custom_components.grid_optimizer.optimizer import Battery

START = datetime(2026, 12, 7, 6, tzinfo=UTC)
BATTERY = Battery(10, 50, 10, 50, 5, 5, 3, 6, 5, 0.9, 0.8, 0)


def test_backup_cannot_use_solar_after_power_runs_out() -> None:
    now = START + timedelta(minutes=5)
    solar = SolarForecast([(START + QUARTER, 4)], BATTERY.inverter_kw)
    battery = replace(BATTERY, initial_soc=12)
    load = {START: 2, START + QUARTER: 2}
    assert backup_runtime(battery, now, load, solar, None) == pytest.approx(0.08)
    # With live solar bridging the first quarter, the battery can use later sunshine.
    assert backup_runtime(battery, now, load, solar, 2) == pytest.approx(
        1 / 6 + 0.25 + (0.2 + 2 * 0.25 * 0.9) * 0.8 / 2
    )


def test_backup_extrapolates_household_load_without_extrapolating_solar() -> None:
    load = {START + i * QUARTER: 0.05 for i in range(192)}
    solar = SolarForecast([(START, 1), (START + QUARTER, 0)], BATTERY.inverter_kw)
    assert backup_runtime(BATTERY, START, load, None, None) == pytest.approx(64)
    assert backup_runtime(BATTERY, START, load, solar, None) == pytest.approx(67.67)


def test_backup_caps_solar_charging_and_available_discharge() -> None:
    solar = SolarForecast([(START, 7)], BATTERY.inverter_kw)
    load = {START: 1, START + QUARTER: 2}
    # First-quarter solar is clipped to 5 kW, and taper caps charging near 100% to 3.2 kW.
    battery = replace(BATTERY, initial_soc=99)
    assert backup_runtime(battery, START, load, solar, None) == pytest.approx(
        0.5 + 9 * 0.8 / 1.5
    )
    assert backup_runtime(BATTERY, START, {START: 6}, solar, None) == 0


@pytest.mark.parametrize("load", [{}, {START: 0}])
def test_backup_needs_a_usable_demand_estimate(load) -> None:
    assert backup_runtime(BATTERY, START, load, None, None) is None


def test_time_to_full_integrates_taper_and_current_power_limits() -> None:
    assert time_to_full(BATTERY, 1, 0) == pytest.approx((4 / 5 + log(5 / 3) / 2) / 0.9)
    # Grid headroom is 3 kW until solar adds 1 kW.
    assert time_to_full(BATTERY, 3, 0) == pytest.approx(5 / 3 / 0.9)
    assert time_to_full(BATTERY, 3, 1) == pytest.approx(
        (4.5 / 4 + log(4 / 3) / 2) / 0.9
    )


def test_time_to_full_does_not_double_count_top_off() -> None:
    battery = replace(BATTERY, initial_soc=90, absorption_kw=5, top_off_hours=2)
    assert time_to_full(battery, 1, 0) == pytest.approx(0.9 / (5 * 0.9) + 2)
    assert time_to_full(replace(battery, initial_soc=99), 1, 0) == 2
    assert time_to_full(replace(battery, top_off_hours=0.01), 1, 0) == pytest.approx(
        1 / (5 * 0.9)
    )
    assert time_to_full(replace(battery, initial_soc=100), 1, 0) == 0


def test_time_to_full_unavailable_if_charge_cannot_complete() -> None:
    assert time_to_full(BATTERY, 6, 0) is None
    assert time_to_full(replace(BATTERY, absorption_kw=0), 1, 0) is None
