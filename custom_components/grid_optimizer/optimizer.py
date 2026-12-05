"""Optimize AC energy flows over a finite price horizon."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import accumulate
from math import log1p
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy.optimize import Bounds, LinearConstraint, OptimizeResult, milp
from scipy.sparse import coo_array

EPS = 1e-6
_TERMINAL_VALUE_FACTOR = 0.98
# EUR per stored kWh below the target battery level, per hour.
_TARGET_SHORTFALL_COST = 0.0005
# Reported SOC, current or planned, from which an early full charge is considered.
_EARLY_FULL_CHARGE_SOC = 95
# Per-slot variable count and positions in the dispatch model.
_WIDTH = 9
_DISCHARGE = 3
_SOC = 5


class NoPlanError(Exception):
    """No actionable schedule could be found."""


@dataclass(frozen=True, slots=True)
class Slot:
    """Forecast for one (possibly partial) market interval."""

    start: datetime
    end: datetime
    buy: float
    sell: float
    load_kw: float
    pv_kw: float = 0
    pv_clipping_kw: float = 0

    @property
    def hours(self) -> float:
        """Return the actual interval duration."""
        return (self.end - self.start).total_seconds() / 3600


@dataclass(frozen=True, slots=True)
class SocScale:
    """Map reported SOC to stored percent through empty, an optional anchor, and full."""

    reported_empty: float = 0.0
    anchor: tuple[float, float] | None = None  # Reported and stored percent.

    def with_anchor(
        self, reported: float, stored: float, min_stored: float = 0.0
    ) -> SocScale:
        """Pin a reading between empty and full to stored energy above the reserve."""
        return replace(
            self, anchor=(reported, min(99.5, max(stored, min_stored + 5.0)))
        )

    def with_top_off(
        self, capacity: float, kwh: float, min_stored: float = 0.0
    ) -> SocScale:
        """Lower the energy stored at a reported 99% by the learned top-off deficit."""
        if self.reported_empty >= 99:
            return self
        stored = max(100 * (capacity - kwh) / capacity, 10.0, min_stored + 5.0)
        return replace(self, anchor=(99.0, min(self.to_stored(99), stored)))

    def to_stored(self, reported: float) -> float:
        """Return stored energy percent, clamping readings below empty to zero."""
        empty = self.reported_empty
        if self.anchor is not None:
            pivot, stored = self.anchor
            if reported >= pivot:
                return min(
                    100.0,
                    stored + (reported - pivot) * (100 - stored) / (100 - pivot),
                )
            return stored * max(0.0, reported - empty) / (pivot - empty)
        if empty in (0, 100):
            return reported
        return max(0.0, (reported - empty) * 100 / (100 - empty))

    def to_reported(self, stored: float) -> float:
        """Return the BMS percentage corresponding to stored energy percent."""
        empty = self.reported_empty
        if self.anchor is not None:
            pivot, anchor = self.anchor
            if stored >= anchor:
                return pivot + (stored - anchor) * (100 - pivot) / (100 - anchor)
            return empty + (pivot - empty) * stored / anchor
        if empty in (0, 100):
            return stored
        return empty + (100 - empty) * stored / 100

    def discharge_floor(self, minimum: float) -> float:
        """Return the reported reserve, or block discharge if empty is 100%."""
        return max(self.reported_empty, self.to_reported(minimum))


@dataclass(frozen=True, slots=True)
class Battery:
    """Battery limits, with reported initial SOC and stored-energy SOC targets."""

    capacity: float
    initial_soc: float
    minimum_soc: float
    terminal_soc: float
    inverter_kw: float
    charge_kw: float
    absorption_kw: float
    import_kw: float
    export_kw: float
    charge_efficiency: float
    discharge_efficiency: float
    wear: float
    maintenance_deadline: datetime | None = None
    top_off_hours: float | None = None
    soc_scale: SocScale = SocScale()
    # EUR an early full charge may add to the plan while none is due.
    full_charge_credit: float | None = None

    @property
    def reserve_energy(self) -> float:
        """Return stored kWh reserved by the minimum SOC and low-cell protection."""
        return self.capacity * (
            1 if self.soc_scale.reported_empty == 100 else self.minimum_soc / 100
        )

    def charge_power(self, soc: float) -> float:
        """Return the configured AC charge rate at the given stored percent."""
        return self.charge_kw - (self.charge_kw - self.absorption_kw) * (
            max(0, soc - 90) / 10
        )

    def charge_hours(self, low: float, high: float, limit: float) -> float:
        """Integrate charging between two stored percentages at the available power."""
        kwh_per_point = self.capacity / (100 * self.charge_efficiency)
        slope = (self.charge_kw - self.absorption_kw) / 10
        if slope == 0:
            return (high - low) * kwh_per_point / limit
        # Charge at the available limit, until the configured taper becomes lower.
        crossing = 90 + (self.charge_kw - limit) / slope
        taper_start = min(high, max(low, crossing))
        tapered_points = high - taper_start
        end_kw = self.charge_power(high)
        return kwh_per_point * (
            (taper_start - low) / limit + log1p(slope * tapered_points / end_kw) / slope
        )


@dataclass(frozen=True, slots=True)
class Dispatch:
    """Recommended average AC power for one slot."""

    slot: Slot
    grid_import_kw: float
    grid_export_kw: float
    charge_kw: float
    discharge_kw: float
    curtailed_pv_kw: float
    end_soc: float

    @property
    def grid_charge_kw(self) -> float:
        """Return the charge supplied by the grid after PV serves the house."""
        return min(self.grid_import_kw, self.charge_kw)

    @property
    def battery_export_kw(self) -> float:
        """Return the export beyond the PV surplus delivered after curtailment."""
        pv_surplus = max(0, self.slot.pv_kw - self.curtailed_pv_kw - self.slot.load_kw)
        return max(0, self.grid_export_kw - pv_surplus)

    @property
    def strategy(self) -> str:
        """Map dispatch to the four existing inverter strategy states."""
        if self.grid_charge_kw > EPS:
            return "import"
        if self.battery_export_kw > EPS:
            return "export"
        if self.discharge_kw > EPS:
            return "forbid"
        return "passthrough"


@dataclass(frozen=True, slots=True)
class Plan:
    """Dispatch and SOC targets on the scale reported by the battery."""

    steps: tuple[Dispatch, ...]
    terminal_target_soc: float
    initial_soc: float
    minimum_soc: float
    maintenance_deadline: datetime | None = None
    top_off_hours: float | None = None
    early_full_charge: bool = False
    # Planned EUR cost of the full charge over the same plan without one.
    full_charge_cost: float | None = None


@dataclass(frozen=True, slots=True)
class PlannedFlow:
    """Total EUR, slot count, and merged spans for one dispatch strategy."""

    total_eur: float
    slot_count: int
    spans: tuple[tuple[datetime, datetime], ...]


def planned_flow(plan: Plan, strategy: Literal["import", "export"]) -> PlannedFlow:
    """Summarize EUR value, slot count, and merged intervals for import or export."""
    total = 0.0
    count = 0
    spans: list[tuple[datetime, datetime]] = []
    for step in plan.steps:
        if step.strategy != strategy:
            continue
        slot = step.slot
        count += 1
        if strategy == "import":
            total += slot.hours * step.grid_charge_kw * slot.buy
        else:
            total += slot.hours * step.battery_export_kw * slot.sell
        if spans and spans[-1][1] == slot.start:
            spans[-1] = (spans[-1][0], slot.end)
        else:
            spans.append((slot.start, slot.end))
    return PlannedFlow(total, count, tuple(spans))


def _plan_full_charge(
    battery: Battery,
    durations: tuple[float, ...],
    initial: float,
    top_off: float | None,
    due: int,
    lower: NDArray[np.float64],
    upper: NDArray[np.float64],
    solve: Callable[..., OptimizeResult],
    *,
    early: bool = False,
) -> tuple[OptimizeResult | None, bool]:
    """Finish a full charge in the cheapest slot by `due`, else the earliest after.

    Also return whether the plan is full by `due`. An early full charge is only
    planned in time, and one that has reached the top continues or is abandoned.
    """
    capacity = battery.capacity
    # Stored energy where the top-off starts, or where an active one has reached.
    top = max(initial, capacity * battery.soc_scale.to_stored(99) / 100)
    resume = early and initial >= top - EPS
    band = capacity - top
    hours = (
        top_off
        if top_off is not None
        and band > EPS
        and battery.reserve_energy < top
        and top_off
        > battery.charge_hours(100 * top / capacity, 100, battery.charge_kw) + EPS
        else None
    )
    ends = tuple(accumulate(durations))
    starts = (0.0, *ends[:-1])
    bulk = battery.charge_kw * battery.charge_efficiency

    def full_by(k: int) -> tuple[NDArray[np.float64], NDArray[np.float64]] | None:
        """Bound a schedule that is full at the end of slot k, if it can fit."""
        lo, hi = lower.copy(), upper.copy()
        if hours is None:
            if initial + bulk * ends[k] < capacity - EPS:
                return None
            lo[k * _WIDTH + _SOC] = capacity
            return lo, hi
        # Like the tracker, count active hours from the top until a discharge, and
        # let stored energy rise from the top to full only as those hours pass.
        # The slot that reaches the top counts, so charging continues through it.
        start = k
        while start >= 0 and ends[k] - starts[start] < hours - EPS:
            start -= 1
        if (
            start < 0
            or (resume and start > 0)
            or initial + bulk * ends[start] < top - EPS
        ):
            return None
        hi[_SOC : start * _WIDTH : _WIDTH] = top
        for i in range(start, k + 1):
            soc = i * _WIDTH + _SOC
            hi[i * _WIDTH + _DISCHARGE] = 0
            lo[soc] = hi[soc] = top + band * min(1.0, (ends[i] - starts[start]) / hours)
        return lo, hi

    # Rank the finish slots by their LP relaxation, which is usually exact, and
    # solve the MILP only while a lower bound could still beat the best plan.
    ranked: list[tuple[float, tuple[NDArray[np.float64], NDArray[np.float64]]]] = []
    for k in range(due + 1):
        if (bounds := full_by(k)) is not None:
            relaxed = solve(*bounds, relaxed=True, graded=False)
            if relaxed.success:
                ranked.append((float(relaxed.fun), bounds))
    ranked.sort(key=lambda option: option[0])
    best: OptimizeResult | None = None
    for bound, bounds in ranked:
        if best is not None and bound >= best.fun - 1e-6 * max(1.0, abs(best.fun)):
            break
        result = solve(*bounds, graded=False)
        if result.success and (best is None or result.fun < best.fun):
            best = result
    if best is not None or early:
        return best, best is not None

    # Too late for the deadline: finish as soon as possible, charging toward it.
    for k in range(due + 1, len(durations)):
        if (bounds := full_by(k)) is not None and solve(*bounds, relaxed=True).success:
            result = solve(*bounds)
            if result.success:
                return result, False
    # Without room for the whole top-off, it can at best progress from now.
    lo, hi = lower.copy(), upper.copy()
    if hours is not None:
        hi[_SOC : len(durations) * _WIDTH : _WIDTH] = np.minimum(
            capacity, top + band * np.asarray(ends) / hours
        )
    return solve(lo, hi), False


def optimize(slots: tuple[Slot, ...], battery: Battery) -> Plan:
    """Minimize net energy cost, crediting usable charge left at the horizon."""
    if not slots:
        raise NoPlanError("No current price interval")

    # Per interval: AC import, export, charge, discharge and PV spill (kWh),
    # end-of-interval stored energy (kWh), two binary direction flags, and the
    # stored energy missing to the target level (kWh).
    width = _WIDTH
    variables = width * len(slots)
    last_soc = variables - width + _SOC
    scale = battery.soc_scale
    reserve = battery.reserve_energy
    initial = battery.capacity * scale.to_stored(battery.initial_soc) / 100
    soc_floor = min(initial, reserve)
    target = battery.capacity * battery.terminal_soc / 100
    shortfall_cap = max(0.0, target - soc_floor)
    durations = tuple(slot.hours for slot in slots)

    deadline = battery.maintenance_deadline
    credit = battery.full_charge_credit if deadline is None else None
    due = len(slots) - 1 if credit is not None else -1
    goals: list[tuple[int, float]] = []
    if deadline is not None:
        # Use the last slot ending by the deadline, or the first if already overdue.
        due = next(
            (i for i in range(len(slots) - 1, -1, -1) if slots[i].end <= deadline), 0
        )
        goals.append((due * width + _SOC, battery.capacity))
    goals.append((last_soc, target))

    total_variables = variables + len(goals)
    lower, upper, cost = np.zeros((3, total_variables), dtype=np.float64)
    integrality = np.zeros(total_variables, dtype=np.uint8)
    rows: list[int] = []
    cols: list[int] = []
    values: list[float] = []
    lhs: list[float] = []
    rhs: list[float] = []

    def constraint(
        coefficients: dict[int, float], hi: float, *, lo: float = -np.inf
    ) -> None:
        rows.extend([len(lhs)] * len(coefficients))
        cols.extend(coefficients)
        values.extend(coefficients.values())
        lhs.append(lo)
        rhs.append(hi)

    discharge_loss = 1 / battery.discharge_efficiency
    discharge_cost = battery.wear / battery.discharge_efficiency + EPS
    taper_kw = battery.charge_kw - battery.absorption_kw
    for index, (slot, h) in enumerate(zip(slots, durations, strict=True)):
        offset = index * width
        imp, exp, chg, dis, spill, soc, buying, charging, short = range(
            offset, offset + width
        )
        pv = slot.pv_kw * h
        net_load = slot.load_kw * h - pv
        import_cap, export_cap = battery.import_kw * h, battery.export_kw * h
        bulk_cap, inverter_cap = battery.charge_kw * h, battery.inverter_kw * h
        clipping = max(slot.pv_clipping_kw * h, pv - inverter_cap, 0)
        spill_cap = max(clipping, -net_load)
        lower[spill] = clipping
        upper[offset : offset + width] = (
            import_cap,
            export_cap,
            bulk_cap,
            inverter_cap,
            spill_cap,
            battery.capacity,
            1,
            1,
            shortfall_cap,
        )
        integrality[buying] = integrality[charging] = 1
        lower[soc] = soc_floor
        cost[offset : offset + 5] = (
            slot.buy + EPS,
            -slot.sell + EPS,
            EPS,
            discharge_cost,
            2 * EPS,
        )
        # Prefer to hold the target level, using the range below it when it pays.
        cost[short] = _TARGET_SHORTFALL_COST * h
        if shortfall_cap > 0:
            constraint({soc: 1, short: 1}, np.inf, lo=target)

        constraint({imp: 1, exp: -1, chg: -1, dis: 1, spill: -1}, net_load, lo=net_load)
        balance = {soc: 1, chg: -battery.charge_efficiency, dis: discharge_loss}
        if index:
            balance[soc - width] = -1
        starting_energy = 0 if index else initial
        constraint(balance, starting_energy, lo=starting_energy)

        # Import can coexist with unavoidable clipping, not elective PV spill.
        constraint({imp: 1, buying: -import_cap}, 0)
        if export_cap > 0:
            constraint({exp: 1, buying: export_cap}, export_cap)
        if spill_cap > clipping:
            constraint({spill: 1, buying: spill_cap - clipping}, spill_cap)
        constraint({chg: 1, charging: -bulk_cap}, 0)
        constraint({dis: 1, charging: inverter_cap}, inverter_cap)
        constraint({dis: 1, spill: -1}, inverter_cap - pv)
        if initial < reserve:
            constraint({soc: 1, charging: reserve - initial}, np.inf, lo=reserve)

        # Hold the bulk rate to 90%, then taper linearly to the absorption rate.
        slope = taper_kw * h / (0.1 * battery.capacity)
        if slope > 0:
            constraint({chg: 1, soc: slope}, bulk_cap + slope * battery.capacity * 0.9)

    # Value stored kWh at what it would cost to charge them again at the cheapest
    # import rate, discounted so known savings take precedence.
    cost[last_soc] = -max(
        0,
        min(slot.buy for slot in slots)
        * _TERMINAL_VALUE_FACTOR
        / battery.charge_efficiency,
    )
    # Soften SOC goals with prioritized slack so unreachable targets degrade cleanly:
    # the deadline SOC, if no full charge fits, takes precedence over the reserve.
    unit_bound = (
        max(abs(slot.buy) + abs(slot.sell) for slot in slots) + battery.wear + 1.0
    ) / min(battery.charge_efficiency, battery.discharge_efficiency)
    for priority, (soc_index, energy) in enumerate(reversed(goals), start=1):
        slack = variables + priority - 1
        upper[slack] = max(0.0, energy - soc_floor)
        cost[slack] = 4.0 * (2**priority) * unit_bound
        constraint({soc_index: 1, slack: 1}, np.inf, lo=energy)

    coordinates = (np.asarray(rows, dtype=np.intp), np.asarray(cols, dtype=np.intp))
    matrix = coo_array(
        (np.asarray(values), coordinates), shape=(len(lhs), total_variables)
    ).tocsc()
    row_lower, row_upper = np.asarray(lhs), np.asarray(rhs)

    def solve(
        lo: NDArray[np.float64],
        hi: NDArray[np.float64],
        *,
        relaxed: bool = False,
        graded: bool = True,
    ) -> OptimizeResult:
        # A full charge that is planned in time replaces the deadline SOC goal,
        # which is the last constraint added.
        rows_lower = row_lower
        if not graded and deadline is not None:
            rows_lower = row_lower.copy()
            rows_lower[-1] = -np.inf
        return milp(
            cost,
            integrality=None if relaxed else integrality,
            bounds=Bounds(lo, hi),
            constraints=LinearConstraint(matrix, rows_lower, row_upper),
            options={"time_limit": 5, "mip_rel_gap": 1e-5},
        )

    top_off = battery.top_off_hours if deadline is not None else None
    early = False
    full_charge_cost: float | None = None
    if deadline is not None:
        result, on_time = _plan_full_charge(
            battery, durations, initial, top_off, due, lower, upper, solve
        )
        assert result is not None
        if on_time and (baseline := solve(lower, upper, graded=False)).success:
            full_charge_cost = float(result.fun - baseline.fun)
    else:
        result = solve(lower, upper)
        if (
            credit is not None
            and result.success
            and result.x is not None
            and max(
                battery.initial_soc,
                scale.to_reported(
                    100 * float(result.x[_SOC:variables:width].max()) / battery.capacity
                ),
            )
            >= _EARLY_FULL_CHARGE_SOC
        ):
            # Take an early full charge when it costs no more than it is worth.
            full, _ = _plan_full_charge(
                battery,
                durations,
                initial,
                battery.top_off_hours,
                due,
                lower,
                upper,
                solve,
                early=True,
            )
            if full is not None:
                extra = float(full.fun - result.fun)
                if extra <= credit + 1e-4 * max(1.0, abs(float(result.fun))):
                    result, early, full_charge_cost = full, True, extra
                    top_off = battery.top_off_hours
    if not result.success or result.x is None:
        raise NoPlanError(str(result.message))
    solution: NDArray[np.float64] = result.x[:variables]

    steps = []
    for slot, h, row in zip(slots, durations, solution.reshape(-1, width), strict=True):
        grid_import, grid_export, charge, discharge, curtailed_pv = (
            max(0.0, float(energy)) / h for energy in row[:5]
        )
        steps.append(
            Dispatch(
                slot,
                grid_import,
                grid_export,
                charge,
                discharge,
                curtailed_pv,
                scale.to_reported(float(row[5]) * 100 / battery.capacity),
            )
        )
    return Plan(
        tuple(steps),
        scale.to_reported(battery.terminal_soc),
        battery.initial_soc,
        scale.discharge_floor(battery.minimum_soc),
        deadline,
        top_off,
        early,
        full_charge_cost,
    )
