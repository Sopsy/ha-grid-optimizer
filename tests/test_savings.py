"""Check the savings comparison against known energy and cost balances."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.grid_optimizer.optimizer import Battery, Dispatch, Plan, Slot
from custom_components.grid_optimizer.savings import estimate_savings

START = datetime(2026, 12, 5, 12, 30, tzinfo=UTC)
BATTERY = Battery(10, 50, 0, 0, 5, 5, 5, 5, 5, 0.9, 0.8, 0.02)


def test_savings_use_the_actual_duration_and_value_stored_energy() -> None:
    middle = START + timedelta(minutes=30)
    later = middle + timedelta(hours=1)
    end = later + timedelta(hours=23, minutes=30)
    plan = Plan(
        (
            Dispatch(Slot(START, middle, 0.1, 0.03, 2), 4, 0, 2, 0, 0, 59),
            Dispatch(Slot(middle, later, 0.4, 0.25, 1, 2), 0, 2.6, 0, 1.6, 0, 39),
            Dispatch(Slot(later, end, 0.2, 0.1, 1), 1, 0, 0, 0, 0, 39),
        ),
        0,
        False,
    )

    savings = estimate_savings(plan, BATTERY)

    assert savings is not None
    assert savings.hours == 25
    assert savings.grid_only_cost == pytest.approx(5.2)
    assert savings.planned_grid_cost == pytest.approx(4.25)
    assert savings.wear_cost == pytest.approx(0.04)
    assert savings.stored_energy_adjustment == pytest.approx(-0.18128)
    assert savings.daily == pytest.approx(0.6995712)


def test_negative_prices_can_result_in_negative_savings() -> None:
    end = START + timedelta(days=1)
    slot = Slot(START, end, -0.3, -0.4, 1, 1)
    plan = Plan((Dispatch(slot, 0, 0, 0, 0, 0, 50),), 0, False)
    savings = estimate_savings(plan, BATTERY)
    assert savings is not None
    assert savings.daily == pytest.approx(-7.2)


def test_no_estimate_without_a_full_day_of_prices() -> None:
    assert estimate_savings(Plan((), 0, False), BATTERY) is None
    end = START + timedelta(days=1, minutes=-15)
    slot = Slot(START, end, 0.1, 0.05, 1)
    plan = Plan((Dispatch(slot, 1, 0, 0, 0, 0, 50),), 0, False)
    assert estimate_savings(plan, BATTERY) is None
