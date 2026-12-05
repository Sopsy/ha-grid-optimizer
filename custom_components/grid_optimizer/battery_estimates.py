"""Estimate backup runtime and time to full without optimizing a schedule."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import log1p

from .forecast import SolarForecast
from .load import QUARTER, PowerForecast, quarter_start
from .optimizer import EPS, Battery

_HOUR = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class BatteryEstimates:
    """The two independent estimates in hours, or None if not estimable."""

    runtime: float | None = None
    time_to_full: float | None = None


def _charge_power(battery: Battery, soc: float) -> float:
    return battery.charge_kw - (battery.charge_kw - battery.absorption_kw) * (
        max(0, soc - 90) / 10
    )


def backup_runtime(
    battery: Battery,
    now: datetime,
    load: PowerForecast,
    solar: SolarForecast | None,
    live_pv_kw: float | None,
) -> float | None:
    """Follow the forecast until the battery cannot cover the load deficit."""
    stored = battery.capacity * battery.initial_soc / 100
    floor = battery.capacity * battery.minimum_soc / 100
    elapsed = demand = 0.0
    quarter = quarter_start(now)
    if quarter not in load:
        return None
    while quarter in load:
        first = elapsed == 0
        start = now if first else quarter
        end = quarter + QUARTER
        hours = (end - start) / _HOUR
        pv = 0.0
        if solar is not None:
            generation, clipping = solar.power(
                start, end, live_pv_kw if first else None
            )
            pv = min(battery.inverter_kw, generation - clipping)
        load_kw = load[quarter]
        net_kw = load_kw - pv
        if net_kw > EPS:
            limit = battery.inverter_kw - pv
            if net_kw > limit + EPS:
                return elapsed
            available = max(0, stored - floor) * battery.discharge_efficiency
            if available < net_kw * hours:
                return elapsed + available / net_kw
            stored -= net_kw * hours / battery.discharge_efficiency
        elif net_kw < 0:
            rate = min(-net_kw, _charge_power(battery, 100 * stored / battery.capacity))
            stored = min(
                battery.capacity, stored + rate * hours * battery.charge_efficiency
            )
        elapsed += hours
        demand += load_kw * hours
        quarter = end

    average_kw = demand / elapsed
    if average_kw <= EPS:
        return None
    return elapsed + max(0, stored - floor) * battery.discharge_efficiency / average_kw


def time_to_full(battery: Battery, load_kw: float, pv_kw: float) -> float | None:
    """Estimate continuous charging with current headroom and configured taper."""
    start = battery.initial_soc
    if start >= 100:
        return 0.0
    limit = min(battery.charge_kw, battery.import_kw + pv_kw - load_kw)
    if limit <= 0 or battery.absorption_kw <= 0:
        return None
    kwh_per_point = battery.capacity / (100 * battery.charge_efficiency)
    slope = (battery.charge_kw - battery.absorption_kw) / 10

    def hours_between(low: float, high: float) -> float:
        if slope == 0:
            return (high - low) * kwh_per_point / limit
        # Charge at the available limit, until the configured taper becomes lower.
        crossing = 90 + (battery.charge_kw - limit) / slope
        taper_start = min(high, max(low, crossing))
        tapered_points = high - taper_start
        end_kw = _charge_power(battery, high)
        return kwh_per_point * (
            (taper_start - low) / limit + log1p(slope * tapered_points / end_kw) / slope
        )

    nominal_top_off = hours_between(max(start, 99), 100)
    return hours_between(start, max(start, 99)) + max(
        nominal_top_off, battery.top_off_hours or 0
    )
