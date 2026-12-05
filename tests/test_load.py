"""Test how the planner learns and uses a household load profile."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.grid_optimizer.load import (
    QUARTER,
    LoadDeviation,
    LoadProfile,
    LoadSample,
    QuarterEnergy,
)
from custom_components.grid_optimizer.load_heat import load_reduction, predict_burn

ZONE = ZoneInfo("Europe/Tallinn")
MONDAY = datetime(2026, 12, 7, 6, tzinfo=UTC)


def load_at(profile, at, weather=None):
    return profile.forecast(at, at + QUARTER, weather=weather).load[at]


def test_cumulative_meter_prorates_crossing_a_boundary_and_drops_partial_data() -> None:
    start = MONDAY + 2 * QUARTER
    meter = QuarterEnergy()
    assert meter.observe(start, 100) == []
    assert meter.observe(start + timedelta(minutes=10), 101) == []
    assert dict(meter.observe(start + timedelta(minutes=20), 103)) == pytest.approx(
        {start.timestamp(): 2}
    )
    assert meter.observe(start + timedelta(minutes=22), 0) == []  # Counter reset.
    assert meter.observe(start + 2 * QUARTER, 1) == []
    assert meter.observe(start + 3 * QUARTER, None) == []
    assert meter.observe(start + 4 * QUARTER, 5) == []
    assert meter.observe(start + 6 * QUARTER, 11) == []  # Unobserved gap.
    assert meter.observe(start + 7 * QUARTER, 11) == [
        ((start + 6 * QUARTER).timestamp(), 0)
    ]


def test_heating_meter_uses_complete_quarters_and_ignores_resets_and_outages():
    profile = LoadProfile(ZONE)

    def observe(minutes, kwh):
        return profile.observe_heating(MONDAY + timedelta(minutes=minutes), kwh)

    assert not observe(0, 100)
    assert not observe(10, 100.5)
    assert not observe(10, 100.5)  # A repeated report keeps the partial quarter.
    assert observe(20, 101)
    assert observe(30, 101)
    snapshot = profile.snapshot()
    assert profile.heating == {MONDAY.timestamp(): 3, (MONDAY + QUARTER).timestamp(): 1}

    assert not observe(35, 1)  # Reset; the quarter containing it is incomplete.
    assert not observe(45, 2)
    assert observe(60, 2)  # An unchanged report is a valid zero-load quarter.
    assert not observe(65, None)
    assert not observe(75, 10)
    assert not observe(110, 30)
    assert profile.heating[(MONDAY + 3 * QUARTER).timestamp()] == 0
    assert len(profile.heating) == 3
    assert len(snapshot.heating) == 2

    # Without a paired weather sample, heating history expires after 8 weeks too.
    assert profile.prune(MONDAY + timedelta(weeks=9))
    assert not profile.heating

    # With a paired hourly weather sample, the matching heating hour stays up to 2 years.
    paired = LoadProfile(
        ZONE,
        [(MONDAY.timestamp(), 4.0, True, 0.0, 0.0, None)],
        {MONDAY.timestamp(): 3.0, (MONDAY + QUARTER).timestamp(): 1.0},
    )
    assert paired.prune(MONDAY + timedelta(weeks=9))
    assert paired.heating == {MONDAY.timestamp(): 3.0}
    assert paired.prune(MONDAY + timedelta(days=731))
    assert not paired.heating


def test_heating_meter_separates_weather_signal_without_adding_load_twice():
    samples = []
    heating = {}
    for day in range(28):
        seen = (MONDAY + timedelta(days=day)).timestamp()
        cold = day % 2 == 0
        # The total alone cannot reveal the heating response: other loads mask it.
        samples.append((seen, 8, True, 0 if cold else 14, 0.0, None))
        heating[seen] = 5 if cold else 1
    now = MONDAY + timedelta(days=28)
    profile = LoadProfile(ZONE, samples, heating)

    def predict(temperature, model=profile):
        return load_at(model, now, lambda _: (temperature, 0.0))

    assert predict(0) > 9
    assert predict(14) < 7
    assert load_at(profile, now) == pytest.approx(8)
    # A meter that doesn't match the household readings must not distort the forecast.
    mismatched = {
        seen: 10 if i > 1 else kw for i, (seen, kw) in enumerate(heating.items())
    }
    assert predict(0, LoadProfile(ZONE, samples, mismatched)) == pytest.approx(8)


@pytest.mark.parametrize("temperature", [-8, 14, None])
def test_metered_and_whole_house_forecast_agree_with_constant_other_load(
    temperature: float | None,
) -> None:
    samples: list[LoadSample] = []
    heating: dict[float, float] = {}
    for day in range(28):
        start = MONDAY + timedelta(days=day)
        cold = day % 2 == 0
        heat_kw, observed_temp = (5, -8) if cold else (1, 14)
        samples.append(
            (start.timestamp(), 3 + heat_kw, True, observed_temp, None, None)
        )
        heating[start.timestamp()] = heat_kw
        later = (start + QUARTER).timestamp()
        samples.append((later, 9, True, observed_temp, None, None))
        if day < 2:
            heating[later] = 1  # Too few pairs to split this slot.

    now = MONDAY + timedelta(days=28)
    end = now + 3 * QUARTER  # The last slot has no routine history at all.
    metered = LoadProfile(ZONE, samples, heating)
    whole = LoadProfile(ZONE, samples)

    def context(_: datetime) -> tuple[float | None, None]:
        return temperature, None

    # Request the opposite day type to exercise the shared slot fallback.
    expected = whole.forecast(now, end, lambda _: False, context).load
    assert metered.forecast(now, end, lambda _: False, context).load == pytest.approx(
        expected
    )
    baseline = whole.forecast(now, end, lambda _: False).load
    if temperature == -8:
        assert expected[now] > baseline[now]
    elif temperature == 14:
        assert expected[now] < baseline[now]
    else:
        assert expected == baseline
    assert expected[now + 2 * QUARTER] == baseline[now + 2 * QUARTER]


def test_learns_time_weighted_quarters_and_distinguishes_weekends():
    profile = LoadProfile(ZONE)
    profile.observe(MONDAY, 1)
    profile.observe(MONDAY + timedelta(minutes=14), 7)
    assert profile.observe(MONDAY + QUARTER, 2)
    assert profile.observe(MONDAY + 2 * QUARTER, 2)

    saturday = MONDAY + timedelta(days=5)
    profile.observe(saturday, 5)
    assert profile.observe(saturday + QUARTER, 5)

    # A reloaded profile retains its history, not the previous live reading.
    reloaded = LoadProfile(ZONE, profile.samples)
    next_monday = MONDAY + timedelta(days=7)
    reloaded.observe(next_monday, 9)
    forecast = reloaded.forecast(next_monday, next_monday + 2 * QUARTER).load
    assert forecast[next_monday] == pytest.approx(1.4)
    assert forecast[next_monday + QUARTER] == pytest.approx(2)
    assert load_at(reloaded, saturday + timedelta(days=7)) == 5

    assert reloaded.observe(next_monday + QUARTER, 3)
    following_monday = next_monday + timedelta(days=7)
    estimate = load_at(reloaded, following_monday)
    assert 1.4 < estimate < 9
    assert estimate > (1.4 + 9) / 2


def test_cold_start_partial_quarter_and_unavailable_readings():
    profile = LoadProfile(ZONE)
    now = MONDAY + timedelta(minutes=5)
    assert profile.forecast(now, now + QUARTER).load == {}
    profile.observe(now, 2)
    assert profile.forecast(now, now + QUARTER).load == {
        MONDAY: 2,
        MONDAY + QUARTER: 2,
    }
    profile.observe(now + timedelta(minutes=5), None)
    assert not profile.observe(MONDAY + QUARTER, 3)
    assert not profile.observe(MONDAY + timedelta(hours=2), 3)
    assert profile.samples == []


def test_current_spike_does_not_replace_future_profile_or_learn_unfinished_slot():
    profile = LoadProfile(ZONE)
    profile.observe(MONDAY, 2)
    profile.observe(MONDAY + QUARTER, 3)
    profile.observe(MONDAY + 2 * QUARTER, 3)
    next_day = MONDAY + timedelta(days=1)
    profile.observe(next_day, 8)
    now = next_day + timedelta(minutes=5)
    profile.observe(now, 2)
    forecast = profile.forecast(now, now + QUARTER).load
    assert forecast[next_day] == pytest.approx(8)
    assert forecast[next_day + QUARTER] == pytest.approx(3)
    assert len(profile.samples) == 2


def test_expired_reading_is_removed_even_when_same_quarter_keeps_learning():
    profile = LoadProfile(ZONE)
    for week, kw in enumerate((9, 2, 2, 2, 2, 2, 2, 2)):
        start = MONDAY + timedelta(weeks=week)
        profile.observe(start, kw)
        profile.observe(start + QUARTER, kw)

    now = MONDAY + timedelta(weeks=8)
    assert profile.forecast(now - QUARTER, now + QUARTER).load[now] > 2
    assert profile.prune(now)
    assert len(profile.samples) == 7
    assert load_at(profile, now) == 2

    later = now + timedelta(weeks=8)
    profile.observe(later, 3)
    assert profile.prune(later)
    assert profile.samples == []
    assert load_at(profile, later) == 3


def test_snapshot_keeps_history_and_latest_reading_independent() -> None:
    profile = LoadProfile(ZONE)
    profile.observe(MONDAY, 2)
    now = MONDAY + QUARTER
    profile.observe(now, 4)
    snapshot = profile.snapshot()

    profile.observe(now + QUARTER, 6)
    assert len(profile.samples) == 2
    assert snapshot.samples == profile.samples[:1]
    assert snapshot.latest_kw == 4
    assert snapshot.forecast(now + QUARTER, now + 2 * QUARTER).load == {
        now + QUARTER: 2
    }


def test_forecast_excludes_expired_and_future_weather_samples() -> None:
    now = MONDAY + timedelta(days=730)
    profile = LoadProfile(
        ZONE,
        [
            (MONDAY.timestamp(), 2, True, 2, 0, None),
            ((now + QUARTER).timestamp(), 7, True, 2, 0, None),
        ],
    )

    assert profile.forecast(now, now + QUARTER, weather=lambda _: (2, 0)).load == {}
    assert profile.prune(now)
    assert profile.samples == []


def test_weekday_holiday_and_working_saturday_use_calendar_profiles():
    holiday = MONDAY + timedelta(days=7)
    saturday = MONDAY + timedelta(days=12)
    next_holiday = MONDAY + timedelta(days=14)

    def workday(at):
        return at in (MONDAY, saturday)

    profile = LoadProfile(ZONE)
    for start, kw in ((MONDAY, 2), (holiday, 5)):
        profile.observe(start, kw, workday)
        profile.observe(start + QUARTER, kw, workday)

    forecast = profile.forecast(saturday, next_holiday + QUARTER, workday).load
    assert forecast[saturday] == 2
    assert forecast[next_holiday] == 5


@pytest.mark.parametrize(
    ("start", "temperature", "sunshine", "shady_kw", "sunny_kw"),
    [(MONDAY, 0, 0.15, 4, 2), (MONDAY + timedelta(weeks=26), 25, 0.7, 2, 4)],
)
def test_sunshine_effect_is_learned_from_recent_weather(
    start, temperature, sunshine, shady_kw, sunny_kw
):
    profile = LoadProfile(ZONE)

    def sunny(_):
        return temperature, sunshine

    def cloudy(_):
        return temperature, sunshine / 6

    for day in range(20):
        at = start + timedelta(days=day)
        kw, context = (shady_kw, cloudy) if day % 2 else (sunny_kw, sunny)
        profile.observe(at, kw, weather=context)
        profile.observe(at + QUARTER, kw, weather=context)

    now = start + timedelta(days=21)
    normal = load_at(profile, now)
    sunny_forecast = load_at(profile, now, sunny)
    cloudy_forecast = load_at(profile, now, cloudy)
    assert abs(sunny_forecast - sunny_kw) < abs(normal - sunny_kw)
    assert abs(cloudy_forecast - shady_kw) < abs(normal - shady_kw)
    assert load_at(profile, now, lambda _: (None, None)) == normal


def test_matches_outdoor_temperature_even_without_sunshine_data():
    profile = LoadProfile(ZONE)
    for day in range(20):
        at = MONDAY + timedelta(days=day)
        temperature, kw = (-8, 5) if day % 2 else (8, 2)
        profile.observe(at, kw)
        profile.observe(
            at + QUARTER, kw, weather=lambda _, temp=temperature: (temp, None)
        )

    now = MONDAY + timedelta(days=21)
    cold = load_at(profile, now, lambda _: (-8, 0.2))
    mild = load_at(profile, now, lambda _: (8, None))
    assert 2 < mild < cold < 5


def test_last_winter_informs_heating_without_reusing_last_winters_routine():
    profile = LoadProfile(ZONE)
    for day in range(28):
        temperature = -10 + day % 7 * 3
        at = MONDAY + timedelta(days=day)
        # Last winter had a much higher routine load; only the heating slope carries over.
        kw = 8 + 0.2 * (18 - temperature)
        for hour in range(8):
            start = at + timedelta(hours=hour)
            profile.observe(start, kw)
            profile.observe(
                start + QUARTER, kw, weather=lambda _, temp=temperature: (temp, 0)
            )

    next_autumn = MONDAY + timedelta(weeks=44)
    for day in range(7, 0, -1):
        at = next_autumn - timedelta(days=day)
        profile.observe(at, 1.2)
        profile.observe(at + QUARTER, 1.2, weather=lambda _: (18, 0))
    assert not profile.prune(next_autumn)

    baseline = load_at(profile, next_autumn)
    cold = load_at(profile, next_autumn, lambda _: (0, 0))
    assert baseline == pytest.approx(1.2)
    assert abs(cold - 4.8) < abs(baseline - 4.8) / 2

    after_retention = MONDAY + timedelta(days=730 + 28)
    assert profile.prune(after_retention)
    assert all(
        row[0] >= (after_retention - timedelta(days=730)).timestamp()
        for row in profile.samples
    )
    assert len(profile.samples) == 7


def test_heat_samples_are_time_weighted_and_outages_are_not_idle():
    profile = LoadProfile(ZONE)
    profile.observe(MONDAY, 3, heat_kw=0)
    profile.observe(MONDAY + timedelta(minutes=5), 3, heat_kw=6)
    profile.observe(MONDAY + QUARTER, 3, heat_kw=None)
    profile.observe(MONDAY + 2 * QUARTER, 3, heat_kw=0)
    profile.observe(MONDAY + 3 * QUARTER, 3, heat_kw=0)
    assert [row[-1] for row in profile.samples] == [4, None, 0]


def test_burn_continuation_distinguishes_warming_and_cooling():
    # The same 3 kW reading occurs on both sides of the peak. Another ignition
    # after the fire goes out must not be part of the predicted continuation.
    curve = (0, 1, 3, 6, 3, 1, 0, 5, 0)
    old = MONDAY.timestamp()
    now = old + 86400
    history = {old + 900 * i: power for i, power in enumerate(curve)}
    assert predict_burn({**history, now - 900: 1}, now, 3, 4) == [6, 3, 1, 0]
    assert predict_burn({**history, now - 900: 6}, now, 3, 4) == [1, 0, 0, 0]
    assert predict_burn({**history, now - 900: 1}, now, 0, 4) == []
    assert predict_burn(history, now, 3, 4) == []
    del history[old + 900 * 3]
    assert predict_burn({**history, now - 900: 1}, now, 3, 4) == []


def test_burn_continuation_stops_at_a_gap_and_excludes_the_current_burn():
    now = MONDAY.timestamp()
    current_burn = {now - 900 * i: power for i, power in enumerate((1, 6, 3, 1), 1)}
    assert predict_burn(current_burn, now, 3, 192) == []
    old = now - 86400
    earlier_burn = {old: 0, old + 900: 1, old + 1800: 3, old + 2700: 6, old + 4500: 2}
    assert predict_burn({**earlier_burn, **current_burn}, now, 3, 192) == []
    earlier_burn[old + 5400] = 0
    assert predict_burn({**earlier_burn, **current_burn}, now, 3, 192) == [6]


def test_delayed_heat_lowers_load_after_the_fire_is_idle() -> None:
    now = MONDAY.timestamp()
    assert load_reduction({now - 900: 4}, now, [0], (0.5, 0.25), 2) == {
        now + 900: 0.5,
        now + 1800: 0.0,
    }


def test_heat_forecast_without_load_or_matching_history() -> None:
    profile = LoadProfile(ZONE)
    end = MONDAY + 2 * QUARTER
    profile.observe(MONDAY, None, heat_kw=2)
    forecasts = profile.forecast(MONDAY, end)
    assert forecasts.heat == {MONDAY: 2}
    assert forecasts.load == {}

    profile.observe(MONDAY, None, heat_kw=0)
    assert profile.forecast(MONDAY, end).heat == {MONDAY: 0, MONDAY + QUARTER: 0}
    profile.observe(MONDAY, None)
    assert profile.forecast(MONDAY, end).heat == {}


@pytest.mark.parametrize(
    "response", ["delayed", "none", "colder_on_burn_days", "few_fires"]
)
def test_only_learned_heat_displacement_changes_near_term_forecast(response):
    profile = LoadProfile(ZONE)
    curve = (0, 0, 1, 3, 6, 3, 1, 0, 0, 0, 0, 0)
    for day in range(14):
        fires = day % 2 == 0 and (response != "few_fires" or day == 0)
        powers = curve if fires else (0,) * len(curve)
        temperature = -8 if fires and response == "colder_on_burn_days" else 4
        for i, power in enumerate(powers):
            when = MONDAY + day * timedelta(days=1) + i * QUARTER
            recent_heat = sum(powers[max(0, i - 2) : i]) / 2
            load = 4 - 0.4 * recent_heat if response in ("delayed", "few_fires") else 4
            if response == "colder_on_burn_days" and not fires:
                load = 6  # Falsely suggests a reduction unless compared in context.
            profile.observe(
                when,
                load,
                weather=lambda _, temp=temperature: (temp, 0),
                heat_kw=power,
            )
        profile.observe(
            when + QUARTER,
            load,
            weather=lambda _, temp=temperature: (temp, 0),
            heat_kw=0,
        )

    now = MONDAY + timedelta(days=14) + 3 * QUARTER
    active = LoadProfile(ZONE, profile.samples.copy())
    fallback = LoadProfile(ZONE, profile.samples.copy())
    for model, measured_heat in ((active, 3), (fallback, None)):
        model.observe(now - QUARTER, 4, heat_kw=1)
        model.observe(now, 3.8, heat_kw=measured_heat)
        model.observe(now + timedelta(minutes=5), 3.8, heat_kw=measured_heat)

    at = now + timedelta(minutes=5)
    end = now + timedelta(days=2)
    forecasts = active.forecast(at, end)
    predicted = forecasts.load
    normal = fallback.forecast(at, end).load
    assert forecasts.heat[now + QUARTER] == 6
    assert predicted[now] == pytest.approx(3.8)
    if response == "delayed":
        assert 3.1 < predicted[now + QUARTER] < 3.4
        assert predicted[now + 2 * QUARTER] < predicted[now + QUARTER]
        assert predicted[now + 5 * QUARTER] < normal[now + 5 * QUARTER]
        assert normal[now + 2 * QUARTER] == pytest.approx(4, abs=0.12)
    else:
        assert predicted == normal
    assert predicted[now + timedelta(hours=3)] == normal[now + timedelta(hours=3)]
    assert predicted[now + timedelta(days=1)] == normal[now + timedelta(days=1)]


def test_masonry_fire_reduces_load_until_observed_cooldown_ends():
    curve = [0, 1, 3, *(6 * (1 - i / 224) for i in range(224))]
    profile = LoadProfile(ZONE)
    for week in range(6):
        start = MONDAY + timedelta(weeks=week)
        for i in range(60 * 4 + 1):
            heat = curve[i] if week % 2 == 0 and i < len(curve) else 0
            profile.observe(start + i * QUARTER, 4 - 0.4 * heat, heat_kw=heat)

    now = MONDAY + timedelta(weeks=6) + 2 * QUARTER
    active = LoadProfile(ZONE, profile.samples)
    idle = LoadProfile(ZONE, profile.samples)
    for model, heat in ((active, 3), (idle, 0)):
        model.observe(now - QUARTER, 4, heat_kw=1 if heat else 0)
        model.observe(now, 2.8, heat_kw=heat)
        model.observe(now + timedelta(minutes=5), 2.8, heat_kw=heat)

    at = now + timedelta(minutes=5)
    end = now + timedelta(hours=60)
    forecasts = active.forecast(at, end)
    predicted = forecasts.load
    normal = idle.forecast(at, end).load
    assert predicted[now] == pytest.approx(2.8)
    for hours in (3, 24, 48):
        when = now + timedelta(hours=hours)
        assert forecasts.heat[when] == pytest.approx(curve[2 + hours * 4])
        assert normal[when] - predicted[when] == pytest.approx(
            0.4 * curve[2 + hours * 4], abs=0.1
        )
    cooled = now + timedelta(hours=59)
    assert forecasts.heat[cooled] == 0
    assert predicted[cooled] == normal[cooled]


def test_deviation_compares_completed_quarters_against_prior_trained_model() -> None:
    profile = LoadProfile(ZONE)
    assert profile.forecast(MONDAY, MONDAY + QUARTER).deviation is None

    # The very first learned quarter has no prior trained history to compare against.
    profile.observe(MONDAY, 2)
    assert profile.observe(MONDAY + QUARTER, 5)
    assert profile.forecast(MONDAY + QUARTER, MONDAY + 2 * QUARTER).deviation is None

    # Once at least one earlier quarter is trained, completed quarters report deviation
    # across the next quarter without leaking the new sample into its own forecast.
    assert profile.observe(MONDAY + 2 * QUARTER, 3)
    for offset in (0, 5, 10):
        at = MONDAY + 2 * QUARTER + timedelta(minutes=offset)
        deviation = profile.forecast(at, at + QUARTER).deviation
        assert deviation == LoadDeviation(MONDAY + QUARTER, 5, 2)
    # A deviation already known for the previous quarter is reused as is.
    assert (
        profile.forecast(at, at + QUARTER, deviation=deviation).deviation is deviation
    )

    # An incomplete quarter clears the deviation once that quarter ends.
    profile.observe(MONDAY + 2 * QUARTER + timedelta(minutes=5), None)
    assert not profile.observe(MONDAY + 3 * QUARTER, 3)
    assert (
        profile.forecast(MONDAY + 3 * QUARTER, MONDAY + 4 * QUARTER).deviation is None
    )

    # Next week's matching slot compares measured load against the learned routine,
    # even though forecast.load during the quarter was overridden by live load.
    next_monday = MONDAY + timedelta(days=7)
    profile.observe(next_monday, 8)
    mid_quarter = next_monday + timedelta(minutes=5)
    profile.observe(mid_quarter, 8)
    assert profile.forecast(mid_quarter, mid_quarter + QUARTER).load[
        next_monday
    ] == pytest.approx(8)
    assert profile.observe(next_monday + QUARTER, 2)
    after_spike = profile.forecast(next_monday + QUARTER, next_monday + 2 * QUARTER)
    assert after_spike.deviation is not None
    assert after_spike.deviation.start == next_monday
    assert after_spike.deviation.measured_kw == pytest.approx(8)
    assert after_spike.deviation.forecast_kw == pytest.approx(2)


def test_deviation_uses_learned_weather_and_heat_and_skips_missing_context() -> None:
    weather_samples: list[LoadSample] = []
    for day in range(20):
        at = MONDAY + timedelta(days=day)
        temp, kw = (-8.0, 5.0) if day % 2 else (8.0, 2.0)
        weather_samples.append((at.timestamp(), kw, True, temp, 0.0, None))
    target = MONDAY + timedelta(days=21)
    cold = LoadProfile(
        ZONE, [*weather_samples, (target.timestamp(), 6.0, True, -8.0, 0.0, None)]
    )
    expected_cold = load_at(
        LoadProfile(ZONE, weather_samples), target, lambda _: (-8.0, 0.0)
    )
    cold_dev = cold.forecast(
        target + QUARTER, target + 2 * QUARTER, weather=lambda _: (-8.0, 0.0)
    ).deviation
    assert cold_dev is not None
    assert cold_dev.measured_kw == 6.0
    assert cold_dev.forecast_kw == pytest.approx(expected_cold)

    missing_temp = LoadProfile(
        ZONE, [*weather_samples, (target.timestamp(), 6.0, True, None, None, None)]
    )
    assert (
        missing_temp.forecast(
            target + QUARTER, target + 2 * QUARTER, weather=lambda _: (-8.0, 0.0)
        ).deviation
        is None
    )

    # Learned external heat displacement adjusts the expected load for active/cooling fires,
    # and withholds deviation if the completed quarter lacked a heat reading.
    heat_profile = LoadProfile(ZONE)
    curve = (0, 0, 1, 3, 6, 3, 1, 0, 0, 0)
    for day in range(14):
        powers = curve if day % 2 == 0 else (0,) * len(curve)
        for i, power in enumerate(powers):
            when = MONDAY + day * timedelta(days=1) + i * QUARTER
            recent_heat = sum(powers[max(0, i - 2) : i]) / 2
            load = 4.0 - 0.5 * power - 0.2 * recent_heat
            heat_profile.observe(when, load, heat_kw=power)
        heat_profile.observe(when + QUARTER, 4.0, heat_kw=0)

    burn_start = MONDAY + timedelta(days=14) + 3 * QUARTER
    with_burn = LoadProfile(
        ZONE,
        [
            *heat_profile.samples,
            ((burn_start - 2 * QUARTER).timestamp(), 4.0, True, None, None, 0.0),
            ((burn_start - QUARTER).timestamp(), 3.5, True, None, None, 1.0),
            (burn_start.timestamp(), 2.8, True, None, None, 3.0),
        ],
    )
    burn_dev = with_burn.forecast(
        burn_start + QUARTER, burn_start + 2 * QUARTER
    ).deviation
    assert burn_dev is not None
    assert burn_dev.measured_kw == pytest.approx(2.8)
    assert burn_dev.forecast_kw == pytest.approx(2.4, abs=0.15)

    missing_heat = LoadProfile(
        ZONE,
        [
            *with_burn.samples[:-1],
            (burn_start.timestamp(), 2.8, True, None, None, None),
        ],
    )
    assert (
        missing_heat.forecast(burn_start + QUARTER, burn_start + 2 * QUARTER).deviation
        is None
    )
