"""Optimize AC energy flows over a finite price horizon."""

from dataclasses import dataclass
from datetime import datetime

import numpy as np
from numpy.typing import NDArray
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_array

EPS = 1e-6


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
    maintenance_due: bool = False
    live_charge_kw: float | None = None
    live_discharge_kw: float | None = None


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
    """Dispatch and the terminal SOC requested from the solver."""

    steps: tuple[Dispatch, ...]
    terminal_target_soc: float
    maintenance_due: bool

    @property
    def next_grid_charge_soc(self) -> float | None:
        """Return the SOC at the end of the next contiguous grid charge."""
        target = None
        for step in self.steps:
            if step.strategy == "import":
                target = step.end_soc
            elif target is not None:
                break
        return target

    @property
    def sell_point(self) -> float | None:
        """Return the lowest net price of any scheduled battery export."""
        return min(
            (step.slot.sell for step in self.steps if step.strategy == "export"),
            default=None,
        )


def optimize(slots: tuple[Slot, ...], battery: Battery) -> Plan:
    """Minimize purchase cost and battery wear minus export revenue."""
    if not slots:
        raise NoPlanError("No current price interval")

    # Per interval: AC import, export, charge, discharge and PV spill (kWh),
    # end-of-interval stored energy (kWh), and two binary direction flags.
    width = 8
    variables = width * len(slots)
    lower, upper, cost = np.zeros((3, variables), dtype=np.float64)
    integrality = np.zeros(variables, dtype=np.uint8)
    rows: list[int] = []
    cols: list[int] = []
    values: list[float] = []
    lhs: list[float] = []
    rhs: list[float] = []

    def constraint(coefficients: dict[int, float], lo: float, hi: float) -> None:
        rows.extend([len(lhs)] * len(coefficients))
        cols.extend(coefficients)
        values.extend(coefficients.values())
        lhs.append(lo)
        rhs.append(hi)

    initial = battery.capacity * battery.initial_soc / 100
    reserve = battery.capacity * battery.minimum_soc / 100
    for index, slot in enumerate(slots):
        offset = index * width
        imp, exp, chg, dis, spill, soc, buying, charging = range(offset, offset + width)
        h = slot.hours
        pv = slot.pv_kw * h
        net_load = slot.load_kw * h - pv
        import_cap, export_cap = battery.import_kw * h, battery.export_kw * h
        bulk_cap, inverter_cap = battery.charge_kw * h, battery.inverter_kw * h
        charge_cap, discharge_cap = bulk_cap, inverter_cap
        if index == 0:
            if battery.live_charge_kw is not None:
                charge_cap = min(charge_cap, battery.live_charge_kw * h)
            if battery.live_discharge_kw is not None:
                discharge_cap = min(discharge_cap, battery.live_discharge_kw * h)
        clipping = max(slot.pv_clipping_kw * h, pv - inverter_cap, 0)
        spill_cap = max(clipping, -net_load)
        lower[spill] = clipping
        upper[offset : offset + width] = (
            import_cap,
            export_cap,
            charge_cap,
            discharge_cap,
            spill_cap,
            battery.capacity,
            1,
            1,
        )
        integrality[buying] = integrality[charging] = 1
        lower[soc] = min(initial, reserve)
        cost[offset : offset + 4] = (
            slot.buy + EPS,
            -slot.sell + EPS,
            EPS,
            battery.wear / battery.discharge_efficiency + EPS,
        )

        constraint({imp: 1, exp: -1, chg: -1, dis: 1, spill: -1}, net_load, net_load)
        balance = {
            soc: 1,
            chg: -battery.charge_efficiency,
            dis: 1 / battery.discharge_efficiency,
        }
        if index:
            balance[soc - width] = -1
        constraint(balance, initial if not index else 0, initial if not index else 0)

        # Import can coexist with unavoidable clipping, not elective PV spill.
        constraint({imp: 1, buying: -import_cap}, -np.inf, 0)
        constraint({exp: 1, buying: export_cap}, -np.inf, export_cap)
        constraint({spill: 1, buying: spill_cap - clipping}, -np.inf, spill_cap)
        constraint({chg: 1, charging: -charge_cap}, -np.inf, 0)
        constraint({dis: 1, charging: discharge_cap}, -np.inf, discharge_cap)
        constraint({dis: 1, spill: -1}, -np.inf, inverter_cap - pv)
        if initial < reserve:
            constraint({soc: 1, charging: reserve - initial}, reserve, np.inf)

        # Hold the bulk rate to 90%, then taper linearly to the absorption rate.
        slope = (
            (battery.charge_kw - battery.absorption_kw) * h / (0.1 * battery.capacity)
        )
        if slope > 0:
            constraint(
                {chg: 1, soc: slope},
                -np.inf,
                bulk_cap + slope * battery.capacity * 0.9,
            )

    coordinates = (np.asarray(rows, dtype=np.intp), np.asarray(cols, dtype=np.intp))
    matrix = coo_array((np.asarray(values), coordinates), shape=(len(lhs), variables))
    limits = LinearConstraint(matrix.tocsc(), lhs, rhs)
    last_soc = variables - 3
    end_floor = lower[last_soc]
    target = 100 if battery.maintenance_due else battery.terminal_soc

    def solve(
        objective: NDArray[np.float64],
    ) -> tuple[int, NDArray[np.float64] | None, str]:
        result = milp(
            objective,
            integrality=integrality,
            bounds=Bounds(lower, upper),
            constraints=limits,
            options={"time_limit": 5, "mip_rel_gap": 0.001},
        )
        return result.status, result.x if result.success else None, result.message

    lower[last_soc] = max(end_floor, battery.capacity * target / 100)
    status, solution, message = solve(cost)
    if status == 2:
        # A short horizon or tight limits can make the target unreachable. In that
        # case maximize reachable SOC first, then find the cheapest way to get there.
        lower[last_soc] = end_floor
        maximize_soc = np.zeros(variables, dtype=np.float64)
        maximize_soc[last_soc] = -1
        _, reachable, _ = solve(maximize_soc)
        if reachable is not None:
            lower[last_soc] = max(lower[last_soc], reachable[last_soc] - EPS)
            _, solution, message = solve(cost)

    if solution is None:
        raise NoPlanError(str(message))

    steps = []
    for index, slot in enumerate(slots):
        imp, exp, chg, dis, spill, soc, _, _ = solution[
            index * width : (index + 1) * width
        ]
        grid_import, grid_export, charge, discharge, curtailed_pv = (
            max(0.0, float(value)) / slot.hours for value in (imp, exp, chg, dis, spill)
        )
        steps.append(
            Dispatch(
                slot,
                grid_import,
                grid_export,
                charge,
                discharge,
                curtailed_pv,
                float(soc) * 100 / battery.capacity,
            )
        )
    return Plan(tuple(steps), target, battery.maintenance_due)
