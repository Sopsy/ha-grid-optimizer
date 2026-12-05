"""Compare the dispatch plan with serving the same load directly from the grid."""

from dataclasses import dataclass

from .optimizer import Battery, Plan

_DAY_HOURS = 24


@dataclass(frozen=True, slots=True)
class Savings:
    """Costs and battery inventory adjustment over the priced horizon, in EUR."""

    hours: float
    grid_only_cost: float
    planned_grid_cost: float
    wear_cost: float
    stored_energy_adjustment: float

    @property
    def daily(self) -> float:
        """Express the savings over the priced horizon as a 24-hour rate."""
        return (
            (
                self.grid_only_cost
                - self.planned_grid_cost
                - self.wear_cost
                + self.stored_energy_adjustment
            )
            * _DAY_HOURS
            / self.hours
        )


def estimate_savings(plan: Plan, battery: Battery) -> Savings | None:
    """Estimate savings only when a full day's worth of prices is available."""
    if not plan.steps:
        return None
    hours = (plan.steps[-1].slot.end - plan.steps[0].slot.start).total_seconds() / 3600
    if hours < _DAY_HOURS:
        return None

    grid_only = planned = discharged = weighted_buy = 0.0
    for step in plan.steps:
        slot = step.slot
        duration = slot.hours
        grid_only += slot.load_kw * slot.buy * duration
        planned += (
            step.grid_import_kw * slot.buy - step.grid_export_kw * slot.sell
        ) * duration
        discharged += step.discharge_kw * duration
        weighted_buy += slot.buy * duration

    # Compare at equal stored energy, valued at the average avoided import price.
    stored_change = (
        (plan.steps[-1].end_soc - battery.initial_soc) * battery.capacity / 100
    )
    adjustment = (
        stored_change * battery.discharge_efficiency * max(0, weighted_buy / hours)
    )
    wear = discharged / battery.discharge_efficiency * battery.wear
    return Savings(hours, grid_only, planned, wear, adjustment)
