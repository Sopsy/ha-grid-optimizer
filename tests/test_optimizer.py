"""Exercise the dispatch model against small schedules with known optima."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from random import Random

import pytest
from scipy.optimize import OptimizeResult

from custom_components.grid_optimizer import optimizer
from custom_components.grid_optimizer.optimizer import (
    Battery,
    Dispatch,
    NoPlanError,
    Plan,
    Slot,
    optimize,
    planned_flow,
)

START = datetime(2026, 12, 5, tzinfo=UTC)
BATTERY = Battery(10, 0, 0, 0, 5, 5, 5, 5, 5, 1, 1, 0)


def slot(
    index: int,
    buy: float,
    sell: float,
    load: float = 0,
    pv: float = 0,
    *,
    minutes: int = 60,
) -> Slot:
    start = START + timedelta(minutes=index * minutes)
    return Slot(
        start,
        start + timedelta(minutes=minutes),
        buy,
        sell,
        load,
        pv,
    )


@pytest.mark.parametrize(("buy", "sell_price"), [(0.06, 0.02), (-0.1, -0.14)])
def test_chooses_best_export_and_saves_energy_for_more_expensive_load(buy, sell_price):
    plan = optimize(
        (slot(0, buy, sell_price), slot(1, 0.3, 0.21), slot(2, 0.5, 0.40, 2)), BATTERY
    )
    charge, early, sell = plan.steps
    assert charge.strategy == "import"
    assert charge.grid_charge_kw == pytest.approx(5)
    assert charge.grid_export_kw == 0
    assert early.grid_export_kw == 0
    assert sell.strategy == "export"
    assert sell.grid_export_kw == pytest.approx(3)
    assert sell.discharge_kw == pytest.approx(5)
    assert charge.end_soc == pytest.approx(50)


def test_wear_and_round_trip_loss_make_small_spread_unprofitable():
    battery = replace(
        BATTERY, charge_efficiency=0.9, discharge_efficiency=0.9, wear=0.02
    )
    plan = optimize((slot(0, 0.10, 0.06), slot(1, 0.22, 0.14)), battery)
    assert all(step.strategy == "passthrough" for step in plan.steps)


def test_free_solar_charges_battery_even_when_horizon_credit_is_zero():
    slots = (slot(0, 0.0, 0.0, load=0, pv=4), slot(1, 0.0, 0.0, load=0, pv=0))
    first, _ = optimize(
        slots, replace(BATTERY, initial_soc=20, export_kw=0, wear=0.02)
    ).steps
    assert first.charge_kw == pytest.approx(4)
    assert first.curtailed_pv_kw == pytest.approx(0)


def test_negative_price_cannot_cycle_at_full_soc_or_import_while_dumping_pv():
    plan = optimize((slot(0, -0.50, -0.30, 1, 2),), replace(BATTERY, initial_soc=100))
    step = plan.steps[0]
    assert step.grid_import_kw == 0
    assert step.grid_export_kw == 0
    assert step.charge_kw == step.discharge_kw == 0
    assert step.curtailed_pv_kw == pytest.approx(1)


@pytest.mark.parametrize(
    ("sell_price", "expected_export"), [(-0.5, 4.56), (0, 4.56), (-1.2, 0)]
)
def test_export_to_make_room_for_paid_charging_only_when_worthwhile(
    sell_price, expected_export
):
    plan = optimize(
        (slot(0, -1, -1.1), slot(1, 0.04, sell_price), slot(2, -1, -1.1)),
        replace(
            BATTERY,
            capacity=4.8,
            charge_efficiency=0.96,
            discharge_efficiency=0.95,
            wear=0.01,
        ),
    )
    first_charge, sale, next_charge = plan.steps
    assert first_charge.grid_export_kw == next_charge.grid_export_kw == 0
    assert sale.grid_import_kw == 0
    assert sale.battery_export_kw == pytest.approx(expected_export)
    assert first_charge.grid_charge_kw + next_charge.grid_charge_kw == pytest.approx(
        10 if expected_export else 5
    )
    assert next_charge.end_soc == pytest.approx(100)
    assert sale.strategy == ("export" if expected_export else "passthrough")


def test_pv_only_export_does_not_trigger_battery_export_mode():
    plan = optimize((slot(0, 0.2, 0.19, 1, 4),), replace(BATTERY, export_kw=2))
    assert plan.steps[0].strategy == "passthrough"
    assert plan.steps[0].grid_export_kw == pytest.approx(2)
    assert plan.steps[0].battery_export_kw == 0


def test_curtailed_pv_does_not_hide_battery_export():
    plan = optimize(
        (slot(0, 0.3, 0.2, pv=1), slot(1, -0.5, -0.6)),
        replace(BATTERY, initial_soc=100, export_kw=1),
    )
    sale, refill = plan.steps
    assert sale.curtailed_pv_kw == pytest.approx(1)
    assert sale.battery_export_kw == pytest.approx(1)
    assert sale.strategy == "export"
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


def test_maintenance_target_uses_best_reachable_soc_and_tapers():
    battery = replace(
        BATTERY,
        initial_soc=90,
        absorption_kw=0.5,
        maintenance_deadline=slot(1, 0.1, 0.08).end,
    )
    plan = optimize((slot(0, 0.5, 0.2),), battery)
    assert plan.steps[0].charge_kw == pytest.approx(5 / 5.5, abs=2e-6)
    assert 90 < plan.steps[0].end_soc < plan.terminal_target_soc == 100
    assert optimize((slot(0, 0.5, 0.2), slot(1, 0.1, 0.08)), battery).steps[
        1
    ].end_soc == pytest.approx(100)


def test_new_cheaper_prices_cannot_postpone_a_due_full_charge():
    before_deadline = (slot(0, 0.2, 0.1), slot(1, 0.1, 0.05))
    after_deadline = (slot(2, 0.01, 0), slot(3, 0.8, 0.3, load=5))
    battery = replace(
        BATTERY,
        initial_soc=50,
        terminal_soc=80,
        maintenance_deadline=before_deadline[-1].end,
    )
    short = optimize(before_deadline, battery)
    extended = optimize(before_deadline + after_deadline, battery)
    assert short.steps == extended.steps[:2]
    assert extended.maintenance_deadline == before_deadline[-1].end
    assert extended.steps[1].end_soc == pytest.approx(100)
    assert extended.steps[-1].end_soc == pytest.approx(80)
    assert extended.terminal_target_soc == 80


@pytest.mark.parametrize("absorption_kw", [5, 4])
def test_maintenance_top_off_charges_across_multiple_slots_before_deadline(
    absorption_kw,
):
    slots = tuple(slot(i, 0.2 if i < 8 else 0.01, 0, minutes=15) for i in range(9))
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99,
        terminal_soc=50,
        absorption_kw=absorption_kw,
        maintenance_deadline=slots[7].end,
        top_off_hours=1.5,
    )
    plan = optimize(slots, battery)
    assert plan.top_off_hours == 1.5
    charging = [step for step in plan.steps[:8] if step.grid_charge_kw > 1e-6]
    assert len(charging) >= 6
    assert 99 < charging[0].end_soc < 100  # A whole-percent controller requests 100%.
    assert plan.steps[7].end_soc == pytest.approx(100)
    assert plan.steps[8].charge_kw == 0
    assert (
        sum(step.charge_kw * step.slot.hours for step in charging)
        >= 1.5 * absorption_kw
    )
    ordinary = replace(battery, maintenance_deadline=None)
    assert optimize(slots, ordinary) == optimize(
        slots, replace(ordinary, top_off_hours=None)
    )


def test_overdue_top_off_keeps_charging_without_claiming_full():
    now = slot(0, 0.5, 0, minutes=15)
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99.8,
        charge_kw=2,
        absorption_kw=2,
        maintenance_deadline=now.start,
        top_off_hours=2,
    )
    (current,) = optimize((now,), battery).steps
    assert current.grid_charge_kw == pytest.approx(2)
    assert 99 < current.end_soc < 100


@pytest.mark.parametrize("hours", [0, 0.05])
def test_short_top_off_does_not_add_headroom_to_nominal_charge(hours):
    current = slot(0, 0.5, 0, minutes=15)
    battery = replace(
        BATTERY, capacity=100, initial_soc=99.8, maintenance_deadline=current.end
    )
    nominal = optimize((current,), battery)
    with_estimate = optimize((current,), replace(battery, top_off_hours=hours))
    assert with_estimate.steps == nominal.steps
    assert with_estimate.steps[0].end_soc == pytest.approx(100)


def test_cheap_export_does_not_dump_a_full_charge_at_the_end_of_the_plan():
    refill = slot(0, 0.149048, 0.04976)
    tail = slot(1, 0.156004, 0.05537, load=1)
    battery = replace(
        BATTERY,
        initial_soc=60,
        terminal_soc=50,
        charge_efficiency=0.96,
        discharge_efficiency=0.95,
        wear=0.01,
        maintenance_deadline=refill.end,
    )
    maintenance = optimize((refill, tail), battery)
    assert maintenance.steps[0].end_soc == pytest.approx(100)
    after_full = optimize(
        (tail,), replace(battery, initial_soc=100, maintenance_deadline=None)
    )
    for plan in (maintenance, after_full):
        assert all(step.battery_export_kw == 0 for step in plan.steps)
        assert plan.steps[-1].discharge_kw == pytest.approx(tail.load_kw)
        assert plan.steps[-1].end_soc == pytest.approx(100 - 10 / 0.95)


def test_leftover_value_keeps_solar_but_does_not_buy_extra_grid_energy():
    plan = optimize(
        (slot(0, 0.16, 0.05, pv=2), slot(1, 0.17, 0.06)),
        replace(BATTERY, charge_efficiency=0.96, discharge_efficiency=0.95, wear=0.01),
    )
    solar, later = plan.steps
    assert solar.charge_kw == pytest.approx(2)
    assert solar.grid_export_kw == 0
    assert solar.grid_import_kw == later.grid_import_kw == 0
    assert later.end_soc == pytest.approx(19.2)


@pytest.mark.parametrize(("sell", "export"), [(0.179, 0), (0.181, 5)])
def test_leftover_value_discounts_the_cheapest_import_price(sell: float, export: int):
    plan = optimize(
        (slot(0, 0.20, 0), slot(1, 0.40, sell)), replace(BATTERY, initial_soc=50)
    )
    assert plan.steps[-1].battery_export_kw == pytest.approx(export)


@pytest.mark.parametrize("buy", [0.04, 0.149048])
def test_full_battery_serves_load_across_rolling_replans_after_expensive_charge(buy):
    refill = slot(-1, 0.5, 0.2)
    battery = replace(
        BATTERY,
        capacity=122.88,
        initial_soc=98,
        minimum_soc=10,
        terminal_soc=50,
        charge_efficiency=0.96,
        discharge_efficiency=0.95,
        wear=0.01,
        maintenance_deadline=refill.end,
    )
    (full,) = optimize((refill,), battery).steps
    assert full.grid_charge_kw > 0
    assert full.end_soc == pytest.approx(100)
    battery = replace(battery, initial_soc=full.end_soc, maintenance_deadline=None)

    slots = tuple(slot(i, buy, buy / 3, load=1.6294, minutes=15) for i in range(4))
    for i, current in enumerate(slots):
        step = optimize(slots[i:], battery).steps[0]
        assert step.discharge_kw == pytest.approx(current.load_kw)
        assert step.grid_import_kw == step.grid_export_kw == 0
        assert step.end_soc < battery.initial_soc
        battery = replace(battery, initial_soc=step.end_soc)


def test_overdue_full_charge_takes_priority_and_keeps_best_reachable_reserve():
    plan = optimize(
        (slot(0, 0.5, 0.2), slot(1, 0.1, 0.05)),
        replace(
            BATTERY,
            maintenance_deadline=START,
            terminal_soc=80,
            charge_kw=3,
            absorption_kw=3,
        ),
    )
    assert [step.end_soc for step in plan.steps] == pytest.approx([30, 60])


def test_infeasible_grid_limit_does_not_return_a_dispatch():
    with pytest.raises(NoPlanError):
        optimize((slot(0, 0.1, 0.05, load=6),), BATTERY)


def test_empty_horizon_reports_missing_current_price_interval() -> None:
    with pytest.raises(NoPlanError, match="No current price interval"):
        optimize((), BATTERY)


def test_solver_limit_does_not_return_a_partial_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def time_limit(*args: object, **kwargs: object) -> OptimizeResult:
        return OptimizeResult(status=1, success=False, message="Time limit", x=[0] * 8)

    monkeypatch.setattr(optimizer, "milp", time_limit)
    with pytest.raises(NoPlanError, match="Time limit"):
        optimize((slot(0, 0.1, 0.05),), BATTERY)


def test_full_market_horizon_stays_within_energy_and_power_limits():
    rng = Random(202612)
    slots = tuple(
        slot(
            i,
            (price := rng.uniform(-0.1, 0.4)) + 0.04,
            price - 0.02,
            load=2,
            minutes=15,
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


def test_planned_flow_counts_battery_mode_slots_and_merges_contiguous_spans() -> None:
    first_start = START + timedelta(minutes=5)
    q1 = START + timedelta(minutes=15)
    q2 = START + timedelta(minutes=30)
    q3 = START + timedelta(minutes=45)
    q4 = START + timedelta(minutes=60)
    q5 = START + timedelta(minutes=75)
    q6 = START + timedelta(minutes=90)
    steps = (
        # Two contiguous import slots (10 min + 15 min), charging 3 kW while house uses 2 kW.
        Dispatch(Slot(first_start, q1, -0.30, -0.40, 2), 5, 0, 3, 0, 0, 40),
        Dispatch(Slot(q1, q2, 0.08, 0.04, 1), 5, 0, 4, 0, 0, 50),
        # Passthrough slot with house grid import and PV-only export: excluded from both.
        Dispatch(Slot(q2, q3, 0.20, 0.15, 1, pv_kw=3), 0, 2, 0, 0, 0, 50),
        # Non-contiguous import slot.
        Dispatch(Slot(q3, q4, 0.04, 0.01, 1), 3, 0, 2, 0, 0, 55),
        # Two contiguous export slots, including PV surplus alongside battery export.
        Dispatch(Slot(q4, q5, 0.50, 0.40, 1, pv_kw=2), 0, 4, 0, 3, 0, 45),
        Dispatch(Slot(q5, q6, 0.60, -0.20, 1), 0, 2, 0, 3, 0, 35),
    )
    plan = Plan(steps, 35)

    imports = planned_flow(plan, "import")
    assert imports.slot_count == 3
    assert imports.spans == ((first_start, q2), (q3, q4))
    assert imports.total_eur == pytest.approx(
        (1 / 6) * 3 * -0.30 + 0.25 * 4 * 0.08 + 0.25 * 2 * 0.04
    )

    exports = planned_flow(plan, "export")
    assert exports.slot_count == 2
    assert exports.spans == ((q4, q6),)
    # First export slot has 1 kW PV surplus (2 kW PV - 1 kW load), so battery export is 3 kW.
    assert exports.total_eur == pytest.approx(0.25 * 3 * 0.40 + 0.25 * 2 * -0.20)

    empty = Plan((steps[2],), 50)
    assert planned_flow(empty, "import") == optimizer.PlannedFlow(0.0, 0, ())
    assert planned_flow(empty, "export") == optimizer.PlannedFlow(0.0, 0, ())
