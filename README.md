# Grid Optimizer for Home Assistant

Grid Optimizer uses your installed Nord Pool integration to plan when to buy, use stored energy, or sell it back. It calculates tariffs and publishes a rolling schedule and power targets. It does **not** write to your inverter.

![Grid Optimizer icon](custom_components/grid_optimizer/brand/icon.png)

### Install

[![Open in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Sopsy&repository=ha-grid-optimizer&category=integration)

1. On Home Assistant **2026.12 or later**, open **Settings → Marketplace → Add from link** and enter `https://github.com/Sopsy/ha-grid-optimizer`. Connect GitHub if prompted, then install Grid Optimizer.
2. Install and configure Home Assistant’s built-in **Nord Pool** integration if you haven’t already. Make sure its selected area has current day-ahead prices. Under **Settings → Devices & services → Add integration**, choose **Grid Optimizer**.
3. Select your Nord Pool entry, price area, battery SOC sensor (`%`), and a measured household power sensor (`W` or `kW`, not net grid power). Choose any optional sources you want to use.
4. Enter the battery and grid limits, then set the battery levels and tariff. Review the published plans before using any recommendations in an automation. To change the tariff, battery levels, or full charge interval later, open **Options** (gear icon). Use **Reconfigure** to change data sources or hardware limits.

On startup, all configured source entities share one grace period of up to 10 seconds. Grid Optimizer proceeds as soon as the inputs are ready. If an input is still missing or invalid after that, its normal fallback or unavailable behavior applies.

#### Battery and grid limits

| Field | What to enter |
| --- | --- |
| Rated battery capacity | Capacity in `kWh` at 100% health. |
| Inverter output limit | AC output limit in `kW`. |
| Max charge power | AC bulk charging limit in `kW`. It cannot exceed the inverter output limit. |
| Charge power at 100% | AC charge power in `kW` at full charge; the target tapers above 90%. Use the bulk limit again to disable tapering. |
| Grid import limit | Total site import in `kW`, including house load and battery charging. Leave headroom for instantaneous spikes. |
| Grid export limit | Total export in `kW`, including solar. Use `0` to prohibit all planned export. |
| Low-cell voltage threshold | With a weakest-cell voltage sensor, use the warning threshold in `V`. See below. |
| Charging and discharging efficiency | Two separate percentages; defaults are 96% and 95%, respectively. |
| Battery wear cost | Cost in `EUR` per stored `kWh` discharged, default `0.01`. |

#### Optional input entities

- **Battery health:** Select a battery management system (BMS) sensor that reports remaining capacity as a percentage (`%`, greater than 0 and at most 100), not the battery's current state of charge. The optimizer uses `rated capacity × health / 100` (e.g. `10 kWh × 80% = 8 kWh`) for its energy and charge-level calculations. Don't reduce the rated capacity yourself if you use this input. Leave it blank to use the configured capacity as-is. If the configured reading is missing or invalid (including `0%`), effective capacity and dispatch stay unavailable until a valid reading returns. Electricity prices are still published.
- **Live charge and discharge limits:** Under **Reconfigure**, select either or both BMS limit sensors in `A` (not measured current) and the battery voltage sensor in `V`. The planner estimates DC power as `A × V / 1000` in kW. It conservatively uses that value as the AC charge cap and applies discharge efficiency to estimate the AC discharge cap. You can also select an AC limit sensor in `W` or `kW`; it does not need voltage. Live limits can only lower the static limits for the current price slot and do not affect the load forecast. Zero disables that direction. If a required reading is unavailable or invalid, dispatch pauses; prices and the load forecast stay available.
- **Minimum cell voltage:** Under **Reconfigure**, select the BMS reading for the weakest cell in `V` or `mV` (not pack voltage). Set **Low-cell voltage threshold** in volts, default `2.95 V`; check this against your battery manufacturer's guidance. At or below the threshold, the planner stops recommending discharge for the current slot and saves the reported SOC as a temporary discharge floor. The floor can only rise on a new trip and survives restarts and voltage rebounds. It clears when SOC reaches `100%` with a valid cell reading above the threshold. An invalid configured cell reading pauses dispatch without clearing the floor. The floor does not change the configured reserve or request a full charge by itself.
- **Solar forecast:** A Helios-compatible `forecast` attribute with `datetime` (ISO timestamp with offset) and `watts` entries. Each sample applies until the next, for up to one hour. Outside its coverage, the planner assumes zero PV unless it has a usable live reading for the current quarter.
- **Live solar power:** Select a solar-only generation sensor in `W` or `kW` during setup or under **Reconfigure**. At each solve, the planner uses the last full minute's time-weighted average for the remaining part of the current quarter, within the active price slot. Later periods still use the solar forecast. The planner falls back to the solar forecast during warm-up or if the reading is invalid or hasn't been reported in two minutes. Meter updates don't trigger solves. If your inverter often curtails solar, measured output may underestimate what's available; leave the input unset if that's a problem on your site.
- **Outdoor temperature:** Select a local temperature sensor in `°C`, `°F`, or `K` during setup or under **Reconfigure**. Grid Optimizer prefers the local reading for the current quarter and for learning how temperature affects household demand. If the sensor is unset or its reading is invalid, it uses the hourly weather forecast for that time, then the weather entity's current temperature if available. Later quarters still use hourly forecasts, not the latest sensor reading. Temperature sensor changes do not trigger an immediate solve.
- **Solar irradiance:** Select a local instantaneous irradiance sensor in `W/m²` during setup or under **Reconfigure**. The load model prefers a time-weighted quarter-hour of irradiance, then calibrated live PV, then the weather estimate. It ignores invalid readings and gaps longer than 10 minutes for irradiance or two minutes for PV. PV needs overlapping readings with irradiance or weather before it can be used as a proxy; snow, shading, and curtailment can make it misleading. Later quarters still use hourly weather, calibrated against local irradiance when enough readings overlap. This does not change the solar generation forecast or trigger extra solves.
- **Weather for load forecast:** In **Reconfigure**, select a local Home Assistant weather entity with an hourly forecast (for example, Met.no). The load model uses observed and forecast outdoor temperature and estimates sunshine from cloud cover (or weather conditions) and the sun’s elevation at your Home Assistant location. This is separate from the Helios forecast used for solar production.
- **Heating electricity meter:** In setup or **Reconfigure**, select a cumulative electrical energy sensor in `kWh` or `Wh` for the main heating system, including any resistive backup. Keep **Household power** measuring the whole house, including heating. Meter readings should be reported regularly (at least every 20 minutes). Grid Optimizer uses matched 15-minute observations to learn heating demand separately from other loads and uses temperature and sunshine forecasts when available. It ignores meter resets and gaps, uses the normal household forecast until it has enough paired readings, and does not solve on meter updates. Changing the meter starts new heating history without clearing the household profile.
- **External heat power:** In setup or **Reconfigure**, optionally select the instantaneous thermal output of a fireplace or other non-electric heater in `W` or `kW`, reporting zero when idle. Do not use a cumulative `kWh` meter or the heat output of the electric heater already included in household demand. The model learns how much electrical demand the heat displaces, including a short delay. It follows similar past burns through their measured cooldown, up to the end of the household forecast (about 48 hours). This includes slow-cooling masonry heaters, but it does not predict new fires or extrapolate past the available observations. It needs several observed fires and comparable idle periods before adjusting the forecast. A missing or invalid reading does not block dispatch. Heat readings do not trigger an immediate solve, and switching or removing the heat sensor clears only its observations.
- **Workday calendar:** Events mark workdays (not holidays). The load forecast groups weekends and holidays as non-workdays. If no calendar is set, or it fails, Monday to Friday count as workdays for tariffs and load forecasting. A failed calendar logs a warning and is retried. The day transfer rate applies from 07:00 to 22:00 in Home Assistant’s time zone, and the off-peak rate applies otherwise.

#### Battery levels and tariff (Options)

| Field | What to enter |
| --- | --- |
| Minimum battery level | Discharge floor, default 10%. |
| End-of-plan reserve | Battery level to keep at the end of the plan, default 20%. It must be at least the minimum. |
| Full charge interval | Days between full charges; `0` (default) disables scheduling but still tracks full charges. |
| Supplier import fee | Supplier markup per imported `kWh`, before VAT. |
| Import taxes | Taxes and levies per imported `kWh`, excluding VAT. |
| Daytime transfer rate | Network charge per imported `kWh` from 07:00–22:00 on workdays. |
| Off-peak transfer rate | Network charge per imported `kWh` at other times. |
| Import VAT | Percentage added to the spot price and import fees. |
| Export fee | Amount per exported `kWh` deducted from spot. |

Tariff fields default to zero; enter your actual `EUR/kWh` rates and VAT before comparing plans. Grid Optimizer records actual 100% SOC readings from solar or grid charging and keeps the last full-charge timestamp across restarts. If no full charge has been recorded, the interval starts at the first valid SOC reading. When due, the solver targets 100% by the end of the available plan, or the highest reachable level. A plan alone never resets the interval.

The buy price is `(spot + supplier fee + import taxes + transfer fee) × (1 + VAT / 100)`. The sell price is `spot − export fee`. The plan ends at the first gap in prices, and tomorrow is added when Nord Pool publishes its prices. After setup, the planner recalculates every five minutes, including quarter-hour boundaries. Load learning continues between solves, but routine fluctuations in voltage, SOC, and other inputs do not trigger new solves. If a required battery or load reading fails, the battery reaches its discharge floor, or a live limit drops below the current target, the integration withdraws the affected recommendation immediately without solving. A new recommendation can resume at the next scheduled solve; prices and the last load forecast remain available.

Today's and tomorrow's published spot prices are saved locally and reused across reloads and restarts for the same Nord Pool entry and price area. Delivery days follow Nord Pool's Oslo time zone. Unpublished tomorrow prices are retried at most every 30 minutes, even across a restart. Tariff changes are applied to the cached spot prices without downloading them again.

The **household load forecast** separates recurring habits from weather. Its workday and non-workday routines use the last eight weeks of time-weighted 15-minute readings, with a three-week half-life. For weather learning it retains one measured quarter per hour with a temperature reading for up to two years, with a 180-day half-life. It learns separate load responses below 18 °C and above 22 °C, and how sunshine modifies them, then adjusts the recent routine using the outdoor temperature forecast. That lets last winter inform the next one without keeping last winter’s household schedule. If weather is missing or there’s too little history, it uses the usual routine. The current quarter can use recent meter readings without replacing the rest of the forecast.

The profile starts from live demand and learns as quarters complete. It is saved across restarts and does not need Recorder or a separate helper. It starts learning fresh readings if you switch power sensors. Allow at least a week to see both day types and longer for useful weather comparisons. Dispatch still pauses if the load meter is invalid or unavailable, even when a learned forecast can be shown.

### Use the plan

Under **Settings → Devices & services → Grid Optimizer**, open the service entry to see the current sensor values together. The table shows the default entity IDs; check Home Assistant for the actual IDs if a name is already taken.

Use the plan to review charging and export times, compare pre-VAT and final import prices, or notify yourself of a recommended charge. Grid Optimizer has no integration-specific automation actions, conditions, or triggers; use Home Assistant’s standard entity and template tools.

| Display name | Entity ID | Meaning |
| --- | --- | --- |
| Planned battery mode | `sensor.planned_battery_mode` | Battery recommendation for the current interval. See the modes below. |
| Level after next grid charge | `sensor.level_after_next_grid_charge` | Projected battery level at the end of the next continuous grid charging block. Unknown if no block is planned. |
| Lowest planned battery sale price | `sensor.lowest_planned_battery_sale_price` | Lowest **net** price of the scheduled battery export slots (`EUR/kWh`). Unknown if none are planned. This is **not** a trigger threshold: use the times and amounts in `plan`. |
| Expected daily savings | `sensor.expected_daily_savings` | Estimated savings in `EUR` per 24 hours versus buying all household electricity directly from the grid. |
| Expected monthly savings | `sensor.expected_monthly_savings` | A 30-day extrapolation of the daily estimate, in `EUR`, not a calendar-month forecast or running total. |
| Household load forecast | `sensor.household_load_forecast` | Estimated demand for the current quarter (`W`). The `forecast` attribute lists about 48 hours of 15-minute estimates as `datetime` (local time with offset) and `watts`. |
| External heat forecast | `sensor.external_heat_forecast` | Only added with an external heat power source. The state is the current thermal output (`W`, treating readings below 50 W as idle). The `forecast` attribute uses the same format as the load forecast, but shows heat output, not electricity saved. It follows an active burn as far as past burns support, shows zero when idle, and is unavailable if the heat input is invalid. |
| Price feed updated | `sensor.price_feed_updated` | When Grid Optimizer last fetched published spot prices from Nord Pool. In the `prices` attribute, `t` is the local delivery start, `p` is the pre-VAT import price, and `r` is raw spot. Prices are in `EUR/kWh`. |
| Import price (excl. VAT) | `sensor.import_price_excl_vat` | Current import price before VAT. Use `buy_eur_per_kwh` on `sensor.planned_battery_mode` for the VAT-inclusive planning price. |
| Import taxes | `sensor.import_taxes` | Configured import taxes and levies (`EUR/kWh`), excluding VAT. |
| Export fee | `sensor.export_fee` | Fee (`EUR/kWh`) subtracted from the spot price. |
| Rated battery capacity | `sensor.rated_battery_capacity` | Configured battery capacity before applying state of health (`kWh`). |
| Effective battery capacity | `sensor.effective_battery_capacity` | Capacity used by the planner after applying state of health, if configured (`kWh`). |
| Minimum battery level | `sensor.minimum_battery_level` | Configured discharge floor (`%`), not the current SOC or end-of-plan reserve. Available even when there is no dispatch plan. |
| Low-cell discharge floor | `sensor.low_cell_discharge_floor` | Temporary discharge floor (`%`), or `0%` when inactive. The planner uses the higher of this and the configured minimum. |
| Last full battery charge | `sensor.last_full_battery_charge` | Time when the battery last reported full. Unknown until Grid Optimizer observes a 100% reading. |
| Charging efficiency | `sensor.charging_efficiency` | Configured battery charging efficiency (`%`; disabled by default). |
| Discharging efficiency | `sensor.discharging_efficiency` | Configured battery discharging efficiency (`%`; disabled by default). |
| Battery wear cost | `sensor.battery_wear_cost` | Configured wear cost (`EUR` per stored `kWh` discharged; disabled by default). |

**Planned battery modes:**

- **Charge from grid** (`import`): Use grid power to charge the battery.
- **Export from battery** (`export`): Discharge the battery to sell power. Solar-only export does not count.
- **Use battery for load** (`forbid`): Discharge to cover some or all household demand, without planned battery export.
- **Hold or charge from solar** (`passthrough`): No battery discharge or grid charging is planned. Solar can still charge the battery, and the home can still draw from the grid.

`sensor.planned_battery_mode` also exposes the full `plan`, including the estimated household demand (`load_kw`), estimated solar generation before curtailment (`pv_kw`), and the dispatch targets `grid_charge_kw`, `battery_charge_kw`, `battery_discharge_kw`, `battery_export_kw`, and total `grid_export_kw`. Use `grid_charge_kw` if your inverter accepts a grid charging target and `grid_export_kw` if it takes a net meter export target. Use the battery power attributes if the inverter takes battery setpoints instead. Power is an **average for the remaining interval**, not instantaneous telemetry. `curtailed_pv_kw` includes estimated PV above the inverter’s output limit and any additional planned curtailment. The integration does not enforce either.

Trigger your automation on relevant attribute changes as well as strategy changes. Always require a usable strategy and check that `valid_until` is in the future before applying a target. Revert to a safe local mode on expiration or unavailability; don’t leave forced charging or exporting active if Home Assistant stops updating. Leave the BMS, inverter limits, and grid protections in place: planned power, even with live inputs, is not a hardware protection.

If you use the low-cell floor in an inverter automation, use the higher of `sensor.minimum_battery_level` and `sensor.low_cell_discharge_floor` for discharge, including in your local fallback. Use the BMS cell reading directly to stop discharge while the cell voltage is low; don't wait for a new plan.

#### Savings estimates

The baseline buys the same forecast household load at the same VAT-inclusive tariffs, without solar or a battery. The plan's cost is its grid purchases minus net export revenue, plus estimated battery wear. To avoid treating energy already in the battery as free, the comparison subtracts the value of any net drawdown and credits any net gain. Stored energy is valued at the horizon's time-weighted import rate (floored at zero), after discharge losses. The attributes show this breakdown for the **priced horizon**, before scaling to 24 hours or 30 days.

Both estimates require a current plan covering at least 24 hours. They can be negative and do not include fixed charges or equipment costs. The monthly estimate assumes similar conditions repeat; it is not a prediction of future prices, weather, or actual bills.

#### Example: notify when grid charging is recommended

Paste this into an automation's YAML editor. It creates a notification, not an inverter command.

```yaml
alias: Grid Optimizer charge recommendation
triggers:
  - trigger: state
    entity_id: sensor.planned_battery_mode
    to: import
conditions:
  - condition: template
    value_template: >-
      {{ as_timestamp(state_attr('sensor.planned_battery_mode', 'valid_until'), 0)
         > as_timestamp(now()) }}
actions:
  - action: persistent_notification.create
    data:
      title: Grid charging recommended
      message: >-
        The current plan recommends charging at
        {{ state_attr('sensor.planned_battery_mode', 'grid_charge_kw') }} kW.
      notification_id: grid_optimizer_charge
```

### Compatibility and limits

Grid Optimizer needs the built-in Nord Pool integration and Home Assistant entities with the units and formats above. It isn't tied to a particular inverter brand or protocol, and doesn't discover or control hardware. It plans one battery bank or system controlled as a unit; independently controlled batteries, unsupported electricity markets, and live current limits without a voltage sensor are not supported. The price horizon stops at the first gap. Load and solar forecasts are estimates, and a fixed-rate inverter may not follow a partial-power charging recommendation.

### Troubleshooting and removal

- **No prices or setup retries:** Check that Nord Pool is enabled, publishes prices for today, and still includes the selected area. If the selection is no longer valid, Grid Optimizer opens an issue under **Settings → System → Repairs** that takes you to **Reconfigure**. Tomorrow may simply not be published yet.
- **Prices work but dispatch is unavailable:** Check **Settings → System → Logs** for `Dispatch unavailable`. Verify that SOC and household demand are available, that any configured battery health reading is above zero, and that optional BMS limits and cell voltage have the units listed above.
- **No planned sale or charge SOC:** `unknown` is normal when the schedule has no battery sale or grid charge. A solar-only export isn't a battery sale.
- **Flat load forecast:** Check the measured household power input. The forecast begins learning when installed; it does not read old Recorder history.
- **Reporting a problem:** Use **Download diagnostics** in Grid Optimizer's integration menu. Grid Optimizer's diagnostics contain statuses, not input entity IDs, measurements, forecasts, plans, or load history. Home Assistant adds its own system and Repairs metadata; review the file before sharing it publicly.

To remove Grid Optimizer, first disable automations that use its sensors and restore safe inverter settings. Delete the entry in **Settings → Devices & services → Grid Optimizer** to remove its entities and locally saved market, load, and full-charge data. Then uninstall it in Marketplace and restart Home Assistant. Nord Pool and your source entities are not removed.

### Development and release

With Python 3.14, install `requirements-test.txt` using `python -m pip install -r requirements-test.txt` and run `python -m pytest`. The model is a mixed-integer linear program: binary direction flags prevent simultaneous import/export and charge/discharge, including at negative prices. It optimizes import cost minus export revenue plus battery wear, with minimum and end-of-plan SOC constraints. It does not predict prices beyond the published horizon.

CI runs strict `mypy` with matching SciPy stubs and enforces 100% config-flow line coverage and more than 95% line coverage in every integration module. Run those checks locally with `python -m mypy`, `python -m coverage run -m pytest`, and `python scripts/check_coverage.py`. The [quality checklist](custom_components/grid_optimizer/quality_scale.yaml) tracks the Home Assistant rules. This custom integration does not carry an official Core rating.

Publish a GitHub release matching the manifest version (`0.1.0`) after the checks pass. For default Marketplace listing, keep the repository public with a description, topics, and issues enabled, then follow the [catalog submission guide](https://contributors.home-assistant.io/marketplace/guides/catalog/). Adding the repository by link does not require catalog inclusion.