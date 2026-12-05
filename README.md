# Grid Optimizer for Home Assistant

Grid Optimizer uses Nord Pool prices, household demand, and battery state of charge to plan when to charge, run the house from the battery, or export. Check the price after fees, see when the next charge is planned, or get notified when the plan recommends grid charging. **It does not control your inverter.**

<!-- ha-marketplace:exclude-start -->
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="custom_components/grid_optimizer/brand/dark_icon.png">
  <img alt="Grid Optimizer icon" src="custom_components/grid_optimizer/brand/icon.png" width="128">
</picture>
<!-- ha-marketplace:exclude-end -->

## Install

You need Home Assistant **2026.12 or later**, the built-in [Nord Pool integration](https://www.home-assistant.io/integrations/nordpool/) with day-ahead prices for your area, and sensors for battery state of charge and whole-house power.

<!-- ha-marketplace:exclude-start -->
[![Open in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Sopsy&repository=ha-grid-optimizer&category=integration)

Open the badge above, or go to **Settings → Marketplace → Add from link** and enter `https://github.com/Sopsy/ha-grid-optimizer`. Connect GitHub if prompted and install Grid Optimizer.
<!-- ha-marketplace:exclude-end -->

1. After installing in Marketplace, open **Settings → Devices & services → Add integration** and choose **Grid Optimizer**.
2. Fill in the four setup screens below. You can leave **Optional data sources** blank. Check the published plan before using it in an automation.

Grid Optimizer works with any inverter or meter brand that supplies the inputs below through Home Assistant. It does not discover hardware. It plans for one battery bank or a system controlled as a unit, not independent batteries. Markets other than Nord Pool are not supported. A fixed-rate inverter may not be able to follow partial-power targets.

## Configuration

Use **Reconfigure** on the integration entry to change sources or hardware limits. Use **Options** (gear icon) for battery levels, full-charge and backup settings, and tariffs.

### Required data sources

| Field | What to select |
| --- | --- |
| Nord Pool entry | An enabled Nord Pool integration entry. |
| Price area | A bidding area configured on that entry, e.g. `FI`. |
| Battery level (%) | The battery's state of charge (SOC) sensor, above 0 up to 100% (`0%` is treated as missing). |
| Household power | Measured total household demand in `W` or `kW`, including electric heating. Do not use net grid power. |

### Optional data sources

Grouped in setup and **Reconfigure** into four collapsible sections (**Battery**, **Grid**, **Solar**, and **Heating, weather, and workdays**); sections with configured inputs open expanded automatically during **Reconfigure**.

| Field | What to select |
| --- | --- |
| Battery health (%) | BMS state of health, not SOC. Values above 100% are capped at rated capacity. A 10 kWh battery at 80% health is planned as 8 kWh; enter the full 10 kWh as rated capacity. Leave blank to use rated capacity. |
| Minimum cell voltage | Weakest-cell reading in `V` or `mV`, not pack voltage. Latches a temporary discharge floor if a cell drops to the low-cell threshold before SOC reaches the configured minimum. |
| Battery power | Measured DC battery power in `W` or `kW`, positive when charging and negative when discharging. Report at least every five minutes, even when unchanged. Used for top-off learning and battery output cost (with optional Live solar power). |
| Grid import energy / Grid export energy | Two distinct cumulative site meters in `kWh` or `Wh`. Set both or neither. Report at least every 20 minutes, including unchanged totals when idle. |
| Heating electricity meter | Cumulative `kWh` or `Wh` for the main electric heater, including resistive backup. Report at least every 20 minutes. Keep heating included in Household power. |
| External heat power | Instantaneous thermal output of a fireplace or other non-electric heater in `W` or `kW`, zero when idle. Do not use a cumulative meter or the output of the electric heater already covered by Household power. |
| Outdoor temperature | Local `°C`, `°F`, or `K` for the current quarter and load learning. |
| Weather for load forecast | A local hourly weather entity, e.g. Met.no. Supplies temperature and a sunshine estimate for household demand, not a solar production forecast. |
| Solar irradiance | Instantaneous local `W/m²`. Improves the load model's sunshine estimate; does not change the solar production forecast. |
| Solar forecast | Helios-compatible sensor with `datetime` (ISO timestamp with offset) and `watts` in its `forecast` attribute. Samples cover up to one hour, stopping at the next sample if earlier. Uncovered periods use zero generation unless live solar is usable for the current quarter. |
| Live solar power | Solar-only generation in `W` or `kW`. Refines the current quarter of the plan and separates free solar when estimating battery output cost. If curtailment often makes measured output lower than what is available, leave this unset. |
| Workday calendar | Events mark **workdays**, not holidays. Without a calendar, Monday–Friday count as workdays for tariffs and load. |

Each measured power source has an **Invert** switch in setup and **Reconfigure** (shown once the sensor is selected). Leave it off unless the sensor uses the opposite sign. For example, enable **Invert battery power** if Deye/Solarman reports positive power on discharge and negative power on charge. Battery power should be positive when charging, and household demand, solar, and heat should be non-negative after conversion. The switches do not change the source entities or cumulative energy meters. If you change the sign of a source used for learning, Grid Optimizer starts that part of its learned history fresh.

### Battery and grid limits

| Field | What to enter |
| --- | --- |
| Rated battery capacity | Nameplate capacity in `kWh` at 100% health. |
| Inverter output limit | AC output limit in `kW`. |
| Max charge power | AC bulk charge limit in `kW`, no higher than the inverter output limit. |
| Charge power at 100% | AC charge limit in `kW` at full charge. Power tapers above 90%; set this to Max charge power to disable tapering. |
| Grid import limit | Total site import in `kW`, including household load and charging. Leave headroom for spikes. |
| Grid export limit | Total site export in `kW`, including solar. `0` forbids planned export. |
| Low-cell voltage threshold | Weakest-cell threshold in `V`, default `2.95`. Use the battery manufacturer's guidance. |
| Charging efficiency | Share of charging energy stored, default 96%. |
| Discharging efficiency | Share of stored energy delivered as AC output, default 95%. |
| Battery wear cost | `EUR` per stored `kWh` discharged, default `0.01`. |

At or below the cell threshold, Grid Optimizer saves the reported SOC as a temporary discharge floor for subsequent plans. The floor survives voltage recovery and restarts and can rise on a new trip. It clears at 100% SOC with a valid cell reading above the threshold. It does not change the reserve or schedule a full charge by itself.

### Battery levels and electricity tariff

| Field | What to enter |
| --- | --- |
| Minimum battery level | Normal discharge floor, default 10%. |
| End-of-plan reserve | Target SOC at the end of the plan, default 50%. It must be at least the minimum; it is not a cap. |
| Full charge interval | Whole days between confirmed full charges. `0` (default) tracks full charges without scheduling them. |
| Backup discharge floor | The SOC at which the inverter stops during an outage. Defaults to the normal minimum; a higher low-cell floor still applies. Only affects backup runtime. |
| Use solar for backup runtime | On by default. Turn off if your inverter cannot use solar during an outage. |
| Supplier import fee | Supplier markup per imported `kWh`, before VAT. |
| Import taxes | Taxes and levies per imported `kWh`, before VAT. |
| Daytime transfer rate | Network charge per imported `kWh` from 07:00 to 22:00 on workdays, in Home Assistant's time zone. |
| Off-peak transfer rate | Network charge per imported `kWh` at all other times. |
| Import VAT | VAT percentage on spot and all import fees and taxes. |
| Export fee | Amount deducted from spot per exported `kWh`. |

Use the variable rates from your supplier and network tariffs in `EUR/kWh`, and enter VAT as a percentage. All tariff fields default to zero. The buy price is `(spot + supplier fee + import taxes + transfer rate) × (1 + VAT / 100)`. The sell price is `spot − export fee` and can be negative.

The planner uses the actual buy and sell prices, including zero and negative prices. It can pay to export if that lowers the total cost of the plan, for example by freeing battery capacity before a slot that pays you to charge. It never plans simultaneous import and export.

## Read the plan

Open **Settings → Devices & services → Grid Optimizer** and select its service. **Planned battery mode** describes the current recommendation:

| State | Meaning |
| --- | --- |
| `import` | Charge from the grid. |
| `export` | Discharge the battery to sell power. Solar-only export doesn't count. |
| `forbid` | Discharge to serve household demand without planned battery export. |
| `passthrough` | No grid charging or discharge. Solar can still charge the battery, and the house may still import. |
| `unknown` | Waiting for readings or a replan; no current recommendation. This is not a planned hold. |
| `unavailable` | Price feed or integration update failed. This is not a planned hold. |

On `sensor.grid_optimizer_battery_dispatch_plan`, the `plan` attribute lists the remaining intervals. The first row is the current recommendation; the last row's `end` and `end_soc` show when the plan ends and the projected battery level then. In each row, `grid_charge_kw` is the grid charging target, `grid_export_kw` is total site export, and `battery_charge_kw` and `battery_discharge_kw` are battery setpoints. `battery_export_kw` is just the battery's share of export. `load_kw` and `pv_kw` are forecasts; `curtailed_pv_kw` includes inverter clipping and any additional planned curtailment. Targets are **averages over the remaining interval**, not live meter readings.

If full charging is enabled, it becomes due once the interval elapses, or on the first valid plan if no full charge is recorded. `maintenance_deadline` gives the end of a fixed 24-hour window; new prices and restarts do not move it. If the available prices don't extend far enough to plan a full charge, the target is the highest reachable SOC by the last known slot. Once overdue, the plan prioritizes charging in the current slot. A confirmed 100% reading from grid or solar charging restarts the interval. `maintenance_top_off_minutes` is the estimated **active charging time left in the top-off**, not the time until the whole battery is full.

### Automations

There are no Grid Optimizer actions, conditions, or triggers. For inverter control, use a Home Assistant state trigger on `sensor.grid_optimizer_planned_battery_mode` without `from` or `to` so changes to the rounded SOC targets also trigger it. If your automation follows precise power setpoints, watch `sensor.grid_optimizer_battery_dispatch_plan` instead and read the first row of its `plan` attribute. Handle `unknown` and `unavailable` in the same automation, for example by stopping grid charging and selling. Published recommendations stay active until the next 5-minute refresh replaces them; the inverter and BMS enforce target SOC and hardware limits directly between solves. If Home Assistant stops updating entirely, a state trigger cannot undo the last inverter command. Use an independent inverter fallback if you need protection against that.

Keep BMS, inverter, and grid protections enabled. Use `sensor.grid_optimizer_battery_discharge_floor` as the discharge floor in automations, including the local fallback. It already combines the configured minimum and the low-cell floor. Use the BMS reading directly to stop discharge on low cell voltage; do not wait for a new plan.

`binary_sensor.grid_optimizer_export_loses_money` reports the cost of exporting in the current slot, not whether export is worthwhile across the plan. If you use it to block export, that automation can override a cost-saving dispatch. The sensor is `off` at zero; use `sensor.grid_optimizer_export_compensation` if you also want to block free export. Use the inverter's solar export control for solar surplus, not the battery-selling switch. Grid Optimizer does not change either setting itself.

If an automation compares `sensor.grid_optimizer_battery_output_cost` with `sensor.grid_optimizer_import_price`, require both sensors to be numeric and check that `priced_energy_percent` is high enough before comparing them.

This example goes in the automation YAML editor. It notifies you when the mode changes to grid charging; it sends no inverter commands.

```yaml
alias: Notify when Grid Optimizer recommends charging
triggers:
  - trigger: state
    entity_id: sensor.grid_optimizer_planned_battery_mode
    to: "import"
actions:
  - action: persistent_notification.create
    data:
      title: Grid charging recommended
      message: >-
        Charge target: {{ state_attr('sensor.grid_optimizer_planned_battery_mode', 'end_soc') }}%.
      notification_id: grid_optimizer_charge
```

## Sensors

These are the default entity IDs. If you rename one or its ID is already in use, check the actual ID in Home Assistant before copying it into an automation.

| Sensor | Default entity ID | What it shows |
| --- | --- | --- |
| Planned battery mode | `sensor.grid_optimizer_planned_battery_mode` | Current inverter recommendation. `end_soc` is the whole-percent charge target during `import`; `discharge_floor` is the rounded-up minimum during `forbid` or `export`. |
| Battery dispatch plan | `sensor.grid_optimizer_battery_dispatch_plan` | Plan start timestamp. The `plan` rows include per-slot prices, power, and SOC targets; reserve and maintenance details are separate attributes. |
| Planned imports | `sensor.grid_optimizer_planned_imports` | Planned battery grid-charging cost in `EUR` across the current plan (`0` when none is scheduled, `unknown` without a plan). `slot_count` shows the number of `import` slots, and `slots` lists merged local `{start, end}` windows. |
| Planned exports | `sensor.grid_optimizer_planned_exports` | Planned battery export compensation in `EUR` across the current plan, excluding solar-only surplus (`0` when none is scheduled, `unknown` without a plan). `slot_count` shows the number of `export` slots, and `slots` lists merged local `{start, end}` windows. |
| Daily savings | `sensor.grid_optimizer_daily_savings` | Measured bill savings in `EUR` since local midnight, resetting to `0` at `00:00` local time. Requires both grid energy meters. |
| Monthly savings | `sensor.grid_optimizer_monthly_savings` | Measured bill savings in `EUR` since `00:00` local time on the first day of the month, resetting to `0` on the first of each month. Requires both grid energy meters. |
| Household load forecast | `sensor.grid_optimizer_household_load_forecast` | Current quarter's demand in `W`. `forecast` lists about 48 hours of 15-minute estimates as `datetime` (local time with offset) and `watts`. |
| Load forecast deviation | `sensor.grid_optimizer_load_forecast_deviation` | Measured minus model-predicted household demand in `W` for the last completed 15-minute quarter (`unknown` until an earlier quarter has been learned and the last quarter was fully observed). Positive means higher demand than predicted. `measured_load_w`, `forecast_load_w`, `window_start`, and `window_end` show the completed local quarter. |
| External heat forecast | `sensor.grid_optimizer_external_heat_forecast` | With External heat power: current thermal output in `W`, zero when idle (within `±50 W`). `forecast` uses the load forecast format but shows heat output, not electricity saved. `unknown` when the input is missing or invalid. |
| Price feed updated | `sensor.grid_optimizer_price_feed_updated` | Last fetch of published Nord Pool prices. In `prices`, `t` is the local delivery start, `p` is pre-VAT import, and `r` is raw spot. Prices are in `EUR/kWh`. |
| Import price | `sensor.grid_optimizer_import_price` | Current all-in buy price in `EUR/kWh`, including VAT. The `before_vat` attribute excludes VAT. |
| Export compensation | `sensor.grid_optimizer_export_compensation` | Current net sell price in `EUR/kWh`, without VAT. |
| Export loses money | `binary_sensor.grid_optimizer_export_loses_money` | `on` when the current spot price minus the export fee is negative, `off` when it is zero or positive, `unknown` without a current price, and `unavailable` if the price feed failed. Applies to any grid export and updates at price boundaries even without a dispatch plan. |
| Effective battery capacity | `sensor.grid_optimizer_effective_battery_capacity` | Capacity the planner uses in `kWh`. The `rated_capacity_kwh` attribute shows the configured value before applying battery health. `unknown` if configured health is missing or invalid. |
| Battery backup runtime | `sensor.grid_optimizer_battery_backup_runtime` | Estimated hours the battery and optional solar could power the house in an outage starting now. Assumes the same loads and inverter limit; not a guarantee through power spikes. |
| Battery time to full | `sensor.grid_optimizer_battery_time_to_full` | Hours to reach 100% if charging now without interruption. Not the scheduled charging time. `unknown` if charging cannot finish under current conditions. |
| Battery output cost | `sensor.grid_optimizer_battery_output_cost` | Estimated average cost per **AC kWh delivered** from stored energy, including conversion losses and wear, or `unknown` until stored energy has a known cost. `priced_energy_percent` shows how much of the stored energy has a known cost. Requires **Battery power** (and uses **Live solar power** when configured to separate free solar); never changes the plan. |
| Battery discharge floor | `sensor.grid_optimizer_battery_discharge_floor` | Battery level in `%` below which the planner won’t discharge. Available without a plan (`unknown` if a configured cell voltage sensor is unreadable). The `configured_minimum_soc` and `low_cell_discharge_floor` attributes show the two inputs; the low-cell floor is `0` when inactive. |
| Last full battery charge | `sensor.grid_optimizer_last_full_battery_charge` | Last confirmed full charge, or `unknown` until one is observed. |

### Historical savings

Daily and monthly savings compare the cost of buying **measured household demand** entirely from the grid with metered import cost minus net export revenue since local midnight (daily) and since `00:00` local time on the first day of the month (monthly). They include solar and battery effects, but exclude fixed charges, equipment costs, wear, and changes in stored energy. A negative value means the system cost more than the grid-only baseline for the measured hours. Check `covered_hours`: gaps and meter resets are not extrapolated, and there is no Recorder backfill. Totals report `unknown` when a grid energy meter is missing, start at and reset to `0` at local midnight, survive restarts, and are not repriced after tariff changes. Changing the household meter, either grid energy meter, or the Nord Pool source starts a new savings history.

## Updates and troubleshooting

- **Refreshes:** The plan, forecasts, and duration estimates refresh every five minutes, including quarter-hour boundaries; Load forecast deviation updates after each completed 15-minute quarter. Meter learning continues between refreshes. Setup does not wait for input sensors; outputs report `unknown` until their inputs are ready, and configured inputs that were unavailable at startup or during a refresh trigger a background update as soon as they become available.
- **Live prices:** Import price, Export compensation, and Export loses money use the same quarter-hour price. They update at the boundary without waiting for the battery solve and become `unknown` together if there is no price for the current quarter (or `unavailable` if the price feed fails).
- **Missing solar data:** Invalid forecast rows are ignored. The planner and battery estimates use the same valid rows, with no forecast solar where data is missing. The current slot can still use live solar power if it is configured and fresh.
- **No prices or setup retries:** Check that Nord Pool is enabled, has today's prices, and still includes your area. A missing, disabled, or changed source creates a fix under **Settings → System → Repairs**. The plan stops at the first gap in prices. Tomorrow's prices are checked starting at 12:55 Oslo time (13:55 Finnish time) every 5 minutes for 30 minutes, and every 30 minutes after that.
- **Prices but no plan:** Look for `Dispatch unavailable` under **Settings → System → Logs**. Check SOC, household power, and any configured optional inputs; if a required or depended-on input is missing at refresh time, dependent outputs report `unknown` until it recovers. The learned routine load forecast stays available when only live household power is missing.
- **No load forecast deviation:** Check that Household power has valid units and sign and reports at least every 20 minutes without gaps. The sensor needs at least one earlier learned quarter and a fully observed previous 15-minute quarter.
- **Flat load forecast:** Check that Household power measures demand, not grid exchange. The profile starts with live demand, persists without Recorder, and starts over if you change the source. Allow at least a week to see both day types and longer for weather learning.
- **Reporting a problem:** Choose **Download diagnostics** from the integration menu and attach it to a [GitHub issue](https://github.com/Sopsy/ha-grid-optimizer/issues). Grid Optimizer includes statuses, not input IDs, readings, forecasts, plans, or load history. Review Home Assistant's system and Repairs metadata before sharing.

## Remove

1. Disable automations using the sensors and restore safe local inverter settings.
2. Delete the Grid Optimizer entry under **Settings → Devices & services**. This removes its entities and saved prices, load history, full-charge and low-cell tracking, savings, and battery cost history. Nord Pool and the input entities stay installed.
3. Uninstall Grid Optimizer in Marketplace and restart Home Assistant.

<!-- ha-marketplace:exclude-start -->
## Development

### How a plan is built

1. [Market cache](custom_components/grid_optimizer/market.py) reads Nord Pool through Home Assistant, converts prices to `EUR/kWh`, and keeps today's and tomorrow's raw prices for the same entry and area. A day is complete only if its intervals run without gaps or overlaps from Oslo midnight to the next Oslo midnight, including daylight-saving changes. Tomorrow's prices are polled from 12:55 Oslo time (every 5 minutes for 30 minutes, then every 30 minutes); retry backoff stays in memory so reloads retry immediately, while cached prices survive restarts so tariff changes can reprice them without fetching again. Calendar failures are logged and retried while tariff-dependent outputs stay `unknown`.
2. [Meter handling](custom_components/grid_optimizer/meter.py) normalizes units and captures both changes and repeated reports, seeding from each sensor's actual `last_reported` timestamp. The [coordinator](custom_components/grid_optimizer/coordinator.py) builds 15-minute demand estimates, aligns them and solar generation with contiguous price slots, and cuts the first slot to start now. For live solar it uses a time-weighted one-minute average only for the remainder of the current quarter within that first slot. During warm-up or when the live reading is invalid or over two minutes old, it uses the solar forecast instead.
3. The coordinator passes a battery snapshot to the [SciPy solver](custom_components/grid_optimizer/optimizer.py) in a Home Assistant executor. Target SOC, current limits, and cell protections are enforced in hardware by the inverter and BMS between 5-minute solves rather than by mid-slot plan withdrawals.
4. The mixed-integer model balances grid, load, solar, and battery energy in each slot. Binary flags prevent simultaneous import/export and charge/discharge, even at negative prices. It minimizes import cost minus export revenue plus battery wear, subject to hardware limits and prioritized SOC goals (maintenance SOC, then end reserve) via slack variables in a single MILP solve. Each stored kWh left at the horizon earns a credit of `max(0, 0.9 × cheapest all-in buy rate × discharge efficiency − wear cost)`. The credit uses neither past charge costs nor a prediction of future prices, and isn't counted as savings.

### Forecasting and battery estimates

- [Load profile](custom_components/grid_optimizer/load.py): time-weighted 15-minute readings build separate workday and non-workday routines over eight weeks (three-week half-life). The weather model retains one temperature-matched quarter per hour for up to two years (180-day half-life) and learns how demand responds below 18 °C and above 22 °C, including the effect of sunshine. It falls back to the routine without usable weather or enough history. Recent meter readings can refine the current quarter without changing the rest, while Load forecast deviation compares each completed quarter against the model trained on earlier quarters.
- [Weather inputs](custom_components/grid_optimizer/load_weather.py): local temperature takes precedence for observations and the current quarter, then that hour's forecast, then the weather entity's current temperature. Future quarters use hourly weather. Observed sunshine uses a quarter of measured irradiance, then calibrated PV, then a weather estimate based on clouds or conditions and sun elevation. Gaps over 10 minutes for irradiance or five minutes for PV are rejected. PV needs overlapping data to calibrate; shading, snow, and curtailment can skew it. Measured irradiance also calibrates the future weather estimate.
- Heating uses matched quarters from the electricity meter to learn heating separately from other loads. It falls back to the whole-house model until enough paired data exists and ignores meter resets and gaps. [External heat](custom_components/grid_optimizer/load_heat.py) learns displaced electrical demand, including a short lag, from several burns and comparable idle periods. It follows a current burn through observed cooldowns (including slow masonry heaters) within the forecast horizon; it cannot predict a new fire. Changing either input resets its own history, not the household routine.
- [Full-charge tracker](custom_components/grid_optimizer/full_charge.py): with Battery power configured, it keeps up to two years of completed, uninterrupted top-offs from 99% to full. It interpolates between median durations for similar ages since the last full charge, plus 20%. For unknown or longer-than-observed ages it uses the longest observation plus 20%; with no history it uses two hours per 14 days, or two hours if the last full charge is unknown. Stale reports don't count as charging. A positive active top-off estimate retains at least 15 minutes until full; the solver models bounded extra headroom, not extra battery capacity, and only does so for maintenance plans.
- [Duration estimates](custom_components/grid_optimizer/battery_estimates.py) need no extra solve. Backup serves load first with solar, then charges with any surplus; beyond the forecast it uses average forecast demand and no further solar. Time to full holds grid headroom, load, and solar constant and accounts for efficiency and taper. It uses the longer of the nominal final percent and the learned top-off, not both.
- [Savings](custom_components/grid_optimizer/savings.py) are settled separately from dispatch. Cumulative meter deltas crossing quarter boundaries are allocated by elapsed time. Only completed quarters with matching demand, grid readings, and prices contribute.
- [Battery output cost](custom_components/grid_optimizer/battery_cost.py) weights measured SOC increases by estimated charging cost, using the all-in import price (including VAT) and treating surplus solar as free to acquire. It includes both conversion losses and configured wear. It estimates the cost of the tracked portion of what's stored, not the value of keeping it for a later slot. History survives restarts; it isn't backfilled. Without Live solar power (or at night when solar is zero or the solar inverter is asleep), charging is priced as grid energy; during daytime solar generation, time-weighted battery, solar, and household power separate solar surplus from grid imports.

### Tests and releases

Use Python 3.14. Run the local checks from the repository root:

```text
python -m pip install -r requirements-test.txt
ruff check custom_components tests scripts
ruff format --check custom_components tests scripts
python -m mypy
python -m coverage run -m pytest
python scripts/check_coverage.py
```

CI uses strict `mypy` with matching SciPy stubs and requires 100% config-flow line coverage and more than 95% in each integration module.

After CI passes, publish a GitHub release matching the [manifest version](custom_components/grid_optimizer/manifest.json). Adding by link does not require a catalog listing. For a default listing, keep the repository public with a description, topics, and issues enabled, and follow the [Marketplace catalog guide](https://contributors.home-assistant.io/marketplace/guides/catalog/).
<!-- ha-marketplace:exclude-end -->