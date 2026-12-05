"""Check that meter readings are normalized before they reach the models."""

import pytest
from homeassistant.core import State

from custom_components.grid_optimizer.meter import energy_kwh


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        ("3000", "Wh", 3),
        ("0", "kWh", 0),
        ("-1", "kWh", None),
        ("2", "kW", None),
        ("unknown", "kWh", None),
        ("inf", "kWh", None),
        (None, None, None),
    ],
)
def test_energy_units_and_invalid_readings(value, unit, expected) -> None:
    state = (
        State("sensor.meter", value, {"unit_of_measurement": unit}) if value else None
    )
    assert energy_kwh(state) == expected
