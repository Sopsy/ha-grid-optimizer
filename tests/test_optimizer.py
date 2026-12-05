"""Exercise the dispatch model against small schedules with known optima."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from random import Random

import pytest

from custom_components.grid_optimizer.optimizer import (
    Battery,
    NoPlanError,
    Slot,
    optimize,
)

START = datetime(2026, 12, 5, tzinfo=UTC)
BATTERY = Battery(10, 0, 0, 0, 5, 5, 5, 5, 5, 1, 1, 0)


def slot(index, buy, sell, load=0, pv=0):
    return Slot(
        START + timedelta(hours=index),
        START + timedelta(hours=index + 1),
        buy,
        sell,
        load,
        pv,
    )


def test_chooses_best_export_and_saves_energy_for_more_expensive_load():
    plan = optimize(
        (slot(0, 0.06, 0.02), slot(1, 0.3, 0.21), slot(2, 0.5, 0.40, 2)), BATTERY
    )
    charge, early, sell = plan.steps
    assert charge.strategy == "import"
    assert charge.grid_charge_kw == pytest.approx(5)
    assert early.grid_export_kw == 0
    assert sell.strategy == "export"
    assert sell.grid_export_kw == pytest.approx(3)
    assert sell.discharge_kw == pytest.approx(5)
    assert plan.sell_point == 0.40
    assert plan.next_grid_charge_soc == pytest.approx(50)


def test_wear_and_round_trip_loss_make_small_spread_unprofitable():
    battery = replace(
        BATTERY, charge_efficiency=0.9, discharge_efficiency=0.9, wear=0.02
    )
    plan = optimize((slot(0, 0.10, 0.06), slot(1, 0.22, 0.14)), battery)
    assert all(step.strategy == "passthrough" for step in plan.steps)
    assert plan.sell_point is None
    assert plan.next_grid_charge_soc is None


@pytest.mark.parametrize("limit", [0, 2, 8])
def test_live_charge_limit_caps_only_the_current_slot(limit):
    plan = optimize(
        (slot(0, 0.01, 0), slot(1, 0.05, 0.04), slot(2, 0.4, 0.35)),
        replace(BATTERY, live_charge_kw=limit),
    )
    current = min(limit, BATTERY.charge_kw)
    assert [step.charge_kw for step in plan.steps] == pytest.approx(
        [current, 5 - current, 0]
    )


@pytest.mark.parametrize(("limit", "discharge"), [(0, 0), (1, 1), (4, 3)])
def test_live_discharge_limit_does_not_reduce_pv_output_or_future_discharge(
    limit, discharge
):
    now, later = optimize(
        (slot(0, 0.4, 0.35, load=1, pv=2), slot(1, 0.3, 0.25)),
        replace(BATTERY, initial_soc=100, live_discharge_kw=limit),
    ).steps
    assert now.discharge_kw == pytest.approx(discharge)
    assert now.curtailed_pv_kw == 0
    assert now.grid_export_kw == pytest.approx(1 + discharge)
    assert later.discharge_kw == pytest.approx(5)


def test_negative_price_cannot_cycle_at_full_soc_or_import_while_dumping_pv():
    plan = optimize((slot(0, -0.50, -0.30, 1, 2),), replace(BATTERY, initial_soc=100))
    step = plan.steps[0]
    assert step.grid_import_kw == 0
    assert step.grid_export_kw == 0
    assert step.charge_kw == step.discharge_kw == 0
    assert step.curtailed_pv_kw == pytest.approx(1)


def test_pv_only_export_does_not_trigger_battery_export_mode():
    plan = optimize((slot(0, 0.2, 0.16, 1, 4),), replace(BATTERY, export_kw=2))
    assert plan.steps[0].strategy == "passthrough"
    assert plan.steps[0].grid_export_kw == pytest.approx(2)
    assert plan.sell_point is None


def test_curtailed_pv_does_not_hide_battery_export():
    plan = optimize(
        (slot(0, 0.3, 0.2, pv=1), slot(1, -0.5, -0.6)),
        replace(BATTERY, initial_soc=100, export_kw=1),
    )
    sale, refill = plan.steps
    assert sale.curtailed_pv_kw == pytest.approx(1)
    assert sale.battery_export_kw == pytest.approx(1)
    assert sale.strategy == "export"
    assert plan.sell_point == 0.2
    assert refill.grid_charge_kw == pytest.approx(1)


@pytest.mark.parametrize("buy", [0.3, -0.5])
def test_can_import_to_serve_load_while_clipping_pv_at_inverter_limit(buy):
    plan = optimize(
        (slot(0, buy, buy - 0.1, load=6, pv=6),),
        replace(BATTERY, initial_soc=100, terminal_soc=100),
    )
    (step,) = plan.steps
    assert step.curtailed_pv_kw == pytest.approx(1)
    assert step.grid_import_kw == pytest.approx(1)


def test_pv_forecast_reduces_grid_charge_and_respects_end_reserve():
    plan = optimize(
        (slot(0, 0.10, 0.05), slot(1, 0.2, 0.10, 1, 4)),
        replace(BATTERY, terminal_soc=40),
    )
    assert plan.steps[0].grid_charge_kw == pytest.approx(1)
    assert plan.steps[1].charge_kw == pytest.approx(3)
    assert plan.steps[-1].end_soc == pytest.approx(40)


def test_below_reserve_can_only_discharge_after_recovery():
    plan = optimize(
        (slot(0, 1, 1), slot(1, -0.1, -0.2), slot(2, 1, 1)),
        replace(BATTERY, initial_soc=10, minimum_soc=30, terminal_soc=30),
    )
    assert plan.steps[0].discharge_kw == 0
    assert plan.steps[1].end_soc == pytest.approx(60)
    assert plan.steps[2].end_soc == pytest.approx(30)


@pytest.mark.parametrize(("initial", "end"), [(22, 22), (24, 24), (30, 24)])
def test_final_slot_respects_a_discharge_floor_above_the_end_reserve(initial, end):
    plan = optimize(
        (slot(0, 0.5, 0.2, load=1),),
        replace(BATTERY, initial_soc=initial, minimum_soc=24, terminal_soc=20),
    )
    assert plan.terminal_target_soc == 20
    assert plan.steps[0].end_soc == pytest.approx(end)
    assert plan.steps[0].grid_charge_kw == 0
    assert plan.steps[0].discharge_kw == pytest.approx((initial - end) / 10)
    assert plan.steps[0].strategy == ("forbid" if initial > end else "passthrough")


@pytest.mark.parametrize("live_charge_kw", [None, 1])
def test_maintenance_target_uses_best_reachable_soc_and_tapers(live_charge_kw):
    battery = replace(
        BATTERY,
        initial_soc=90,
        absorption_kw=0.5,
        maintenance_due=True,
        live_charge_kw=live_charge_kw,
    )
    plan = optimize((slot(0, 0.5, 0.2),), battery)
    assert plan.steps[0].charge_kw == pytest.approx(5 / 5.5, abs=2e-6)
    assert 90 < plan.steps[0].end_soc < plan.terminal_target_soc == 100
    assert optimize((slot(0, 0.5, 0.2), slot(1, 0.1, 0.08)), battery).steps[
        1
    ].end_soc == pytest.approx(100)


def test_infeasible_grid_limit_does_not_return_a_dispatch():
    with pytest.raises(NoPlanError):
        optimize((slot(0, 0.1, 0.05, load=6),), BATTERY)


def test_empty_horizon_reports_missing_current_price_interval() -> None:
    with pytest.raises(NoPlanError, match="No current price interval"):
        optimize((), BATTERY)


def test_full_market_horizon_stays_within_energy_and_power_limits():
    rng = Random(202612)
    slots = tuple(
        Slot(
            START + timedelta(minutes=i * 15),
            START + timedelta(minutes=(i + 1) * 15),
            (price := rng.uniform(-0.1, 0.4)) + 0.04,
            price - 0.02,
            2,
            0,
        )
        for i in range(192)
    )
    battery = replace(
        BATTERY,
        initial_soc=75,
        terminal_soc=20,
        minimum_soc=10,
        charge_efficiency=0.96,
        discharge_efficiency=0.95,
    )
    plan = optimize(slots, battery)
    soc = battery.capacity * battery.initial_soc / 100
    for step in plan.steps:
        assert min(step.grid_import_kw, step.grid_export_kw) < 1e-5
        assert min(step.charge_kw, step.discharge_kw) < 1e-5
        assert step.grid_export_kw <= battery.export_kw + 1e-5
        assert step.charge_kw <= battery.charge_kw + 1e-5
        assert (
            step.grid_import_kw
            - step.grid_export_kw
            + step.discharge_kw
            - step.charge_kw
            == pytest.approx(2)
        )
        soc += (
            step.charge_kw * battery.charge_efficiency
            - step.discharge_kw / battery.discharge_efficiency
        ) * step.slot.hours
        assert step.end_soc == pytest.approx(soc / battery.capacity * 100)
        assert battery.minimum_soc - 1e-5 <= step.end_soc <= 100 + 1e-5
    assert plan.steps[-1].end_soc >= battery.terminal_soc - 1e-5
