"""Optimize AC energy flows over a finite price horizon."""

from dataclasses import dataclass
from datetime import datetime
from math import expm1, log
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_array

EPS = 1e-6
_TERMINAL_VALUE_FACTOR = 0.9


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
class Battery:
    """Battery and grid limits, with efficiencies expressed as fractions."""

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
    """Dispatch and the SOC bounds requested from the solver."""

    steps: tuple[Dispatch, ...]
    terminal_target_soc: float
    initial_soc: float = 0.0
    minimum_soc: float = 0.0
    maintenance_deadline: datetime | None = None
    top_off_hours: float | None = None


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


def _top_off_energy(battery: Battery, hours: float) -> float:
    """Work backward from full using the configured taper and then the bulk rate."""
    absorption = battery.absorption_kw * battery.charge_efficiency
    bulk = battery.charge_kw * battery.charge_efficiency
    if not 0 < absorption < bulk:
        return hours * absorption
    slope = (bulk - absorption) / (0.1 * battery.capacity)
    taper_hours = log(bulk / absorption) / slope
    return absorption * expm1(slope * min(hours, taper_hours)) / slope + bulk * max(
        0, hours - taper_hours
    )


def optimize(slots: tuple[Slot, ...], battery: Battery) -> Plan:
    """Minimize net energy cost, crediting usable charge left at the horizon."""
    if not slots:
        raise NoPlanError("No current price interval")

    # Per interval: AC import, export, charge, discharge and PV spill (kWh),
    # end-of-interval stored energy (kWh), and two binary direction flags.
    width = 8
    variables = width * len(slots)
    last_soc = variables - 3
    target = battery.terminal_soc
    goals: list[tuple[int, float]] = []
    deadline = battery.maintenance_deadline
    if deadline is not None:
        # Use the last slot ending by the deadline, or the first if already overdue.
        index = next(
            (i for i in range(len(slots) - 1, -1, -1) if slots[i].end <= deadline), 0
        )
        if index == len(slots) - 1:
            target = 100
        else:
            goals.append(((index + 1) * width - 3, battery.capacity))
    goals.append((last_soc, battery.capacity * target / 100))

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

    reserve = battery.capacity * battery.minimum_soc / 100
    top_off = battery.top_off_hours if deadline is not None else None
    initial = battery.capacity * battery.initial_soc / 100
    nominal_top = battery.capacity * 0.99
    estimated_top = nominal_top
    if top_off is not None and reserve < nominal_top and battery.initial_soc < 100:
        # A drifting BMS can report 99% early. Model extra headroom, not extra capacity.
        estimated_top = min(
            nominal_top,
            max(
                (reserve + nominal_top) / 2,
                battery.capacity - _top_off_energy(battery, top_off),
            ),
        )
    if estimated_top < nominal_top:
        initial = min(initial, nominal_top)
        initial -= (
            (nominal_top - estimated_top)
            * max(0, initial - reserve)
            / (nominal_top - reserve)
        )
    soc_floor = min(initial, reserve)
    discharge_loss = 1 / battery.discharge_efficiency
    discharge_cost = battery.wear / battery.discharge_efficiency + EPS
    taper_kw = battery.charge_kw - battery.absorption_kw
    durations = tuple(slot.hours for slot in slots)
    for index, (slot, h) in enumerate(zip(slots, durations, strict=True)):
        offset = index * width
        imp, exp, chg, dis, spill, soc, buying, charging = range(offset, offset + width)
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

    # Value stored kWh at what they can save later, net of discharge losses and
    # wear. Discount the cheapest import rate so known savings take precedence.
    cost[last_soc] = -max(
        0,
        min(slot.buy for slot in slots)
        * _TERMINAL_VALUE_FACTOR
        * battery.discharge_efficiency
        - battery.wear,
    )
    # Soften SOC goals with prioritized slack so unreachable targets degrade cleanly
    # in a single solve: maintenance SOC takes precedence over the horizon reserve.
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
    )
    result = milp(
        cost,
        integrality=integrality,
        bounds=Bounds(lower, upper),
        constraints=LinearConstraint(matrix.tocsc(), lhs, rhs),
        options={"time_limit": 5, "mip_rel_gap": 1e-5},
    )
    if not result.success or result.x is None:
        raise NoPlanError(str(result.message))
    solution: NDArray[np.float64] = result.x[:variables]

    steps = []
    full = False
    for slot, h, row in zip(slots, durations, solution.reshape(-1, width), strict=True):
        grid_import, grid_export, charge, discharge, curtailed_pv = (
            max(0.0, float(energy)) / h for energy in row[:5]
        )
        energy = float(row[5])
        full |= energy >= battery.capacity - EPS
        if not full and estimated_top < nominal_top and energy > reserve:
            if energy <= estimated_top:
                energy = reserve + (energy - reserve) * (nominal_top - reserve) / (
                    estimated_top - reserve
                )
            else:
                energy = nominal_top + (energy - estimated_top) * (
                    battery.capacity - nominal_top
                ) / (battery.capacity - estimated_top)
        steps.append(
            Dispatch(
                slot,
                grid_import,
                grid_export,
                charge,
                discharge,
                curtailed_pv,
                energy * 100 / battery.capacity,
            )
        )
    return Plan(
        tuple(steps),
        target,
        battery.initial_soc,
        battery.minimum_soc,
        deadline,
        top_off,
    )
