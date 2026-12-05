"""Constants for Grid Optimizer."""

DOMAIN = "grid_optimizer"
DEFAULT_LOW_CELL_VOLTAGE = 2.95
DISPATCH_INPUTS = (
    "soc",
    "battery_health",
    "live_charge_limit",
    "live_discharge_limit",
    "battery_voltage",
)
