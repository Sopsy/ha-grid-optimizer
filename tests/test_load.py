"""Test how the planner learns and uses a household load profile."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.grid_optimizer.load import LoadProfile
from custom_components.grid_optimizer.load_heat import load_reduction, predict_burn

ZONE = ZoneInfo("Europe/Tallinn")
MONDAY = datetime(2026, 12, 7, 6, tzinfo=UTC)
QUARTER = timedelta(minutes=15)


def test_heating_meter_uses_complete_quarters_and_ignores_resets_and_outages():
    profile = LoadProfile(ZONE)

    def observe(minutes, kwh):
        return profile.observe_heating(MONDAY + timedelta(minutes=minutes), kwh)

    assert not observe(0, 100)
    assert not observe(0, 100)
    assert not observe(10, 100.5)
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

    assert profile.prune(MONDAY + timedelta(weeks=9))
    assert profile.heating == {MONDAY.timestamp(): 3}
    assert profile.prune(MONDAY + timedelta(days=731))
    assert not profile.heating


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
        return model.forecast(
            now, now + QUARTER, weather=lambda _: (temperature, 0.0)
        ).load[now]

    assert predict(0) > 9
    assert predict(14) < 7
    assert profile.forecast(now, now + QUARTER).load[now] == pytest.approx(8)
    # A meter that doesn't match the household readings must not distort the forecast.
    mismatched = {
        seen: 10 if i > 1 else kw for i, (seen, kw) in enumerate(heating.items())
    }
    assert predict(0, LoadProfile(ZONE, samples, mismatched)) == pytest.approx(8)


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
    assert reloaded.forecast(saturday, saturday + QUARTER).load[saturday] == 5

    assert reloaded.observe(next_monday + QUARTER, 3)
    following_monday = next_monday + timedelta(days=7)
    estimate = reloaded.forecast(following_monday, following_monday + QUARTER).load
    assert 1.4 < estimate[following_monday] < 9
    assert estimate[following_monday] > (1.4 + 9) / 2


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
    assert profile.forecast(now, now + QUARTER).load[now] == 2

    later = now + timedelta(weeks=8)
    profile.observe(later, 3)
    assert profile.prune(later)
    assert profile.samples == []
    assert profile.forecast(later, later + QUARTER).load[later] == 3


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
            (MONDAY.timestamp(), 2, True, 2, 0),
            ((now + QUARTER).timestamp(), 7, True, 2, 0),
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
    normal = profile.forecast(now, now + QUARTER).load[now]
    sunny_forecast = profile.forecast(now, now + QUARTER, weather=sunny).load[now]
    cloudy_forecast = profile.forecast(now, now + QUARTER, weather=cloudy).load[now]
    assert abs(sunny_forecast - sunny_kw) < abs(normal - sunny_kw)
    assert abs(cloudy_forecast - shady_kw) < abs(normal - shady_kw)
    assert (
        profile.forecast(now, now + QUARTER, weather=lambda _: (None, None)).load[now]
        == normal
    )


def test_matches_outdoor_temperature_even_without_sunshine_data():
    profile = LoadProfile(ZONE)
    for day in range(20):
        at = MONDAY + timedelta(days=day)
        temperature, kw = (-8, 5) if day % 2 else (8, 2)
        profile.observe(at, kw)
        profile.observe(at + QUARTER, kw, weather=lambda _: (temperature, None))

    now = MONDAY + timedelta(days=21)
    cold = profile.forecast(now, now + QUARTER, weather=lambda _: (-8, 0.2)).load[now]
    mild = profile.forecast(now, now + QUARTER, weather=lambda _: (8, None)).load[now]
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
            profile.observe(start + QUARTER, kw, weather=lambda _: (temperature, 0))

    next_autumn = MONDAY + timedelta(weeks=44)
    for day in range(7, 0, -1):
        at = next_autumn - timedelta(days=day)
        profile.observe(at, 1.2)
        profile.observe(at + QUARTER, 1.2, weather=lambda _: (18, 0))
    assert not profile.prune(next_autumn)

    baseline = profile.forecast(next_autumn, next_autumn + QUARTER).load[next_autumn]
    cold = profile.forecast(
        next_autumn, next_autumn + QUARTER, weather=lambda _: (0, 0)
    ).load[next_autumn]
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
    profile = LoadProfile(ZONE, [(MONDAY.timestamp() - 900, 3, True, -4, None)])
    assert profile.samples[0][-1] is None
    profile.observe(MONDAY, 3, heat_kw=0)
    profile.observe(MONDAY + timedelta(minutes=5), 3, heat_kw=6)
    profile.observe(MONDAY + QUARTER, 3, heat_kw=None)
    profile.observe(MONDAY + 2 * QUARTER, 3, heat_kw=0)
    profile.observe(MONDAY + 3 * QUARTER, 3, heat_kw=0)
    assert [row[-1] for row in profile.samples] == [None, 4, None, 0]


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

    profile.observe(MONDAY, None, heat_kw=0.04)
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
                when, load, weather=lambda _: (temperature, 0), heat_kw=power
            )
        profile.observe(
            when + QUARTER, load, weather=lambda _: (temperature, 0), heat_kw=0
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
