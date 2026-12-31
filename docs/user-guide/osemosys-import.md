# Importing an OSeMOSYS Model

ESFEX reads an [OSeMOSYS](https://osemosys.org) model and writes its electricity part as an ESFEX project (`.esfexp`). The model is read by [otoole](https://otoole.readthedocs.io), OSeMOSYS's own reader: a MathProg data file (`.txt`, `.dat`), a folder of otoole CSV files or an Excel workbook. Each element is translated by one rule. What has no ESFEX counterpart is named in a report, as the [PyPSA importer](pypsa-import.md) does.

Where the two models differ and more than one translation is reasonable (the *friction points* below), the choice is yours: the Studio's import window, the `esfex import osemosys` command and the Python API take the same options.

| Where | How |
|---|---|
| Studio | **File → Import from Another Tool...**, tool *OSeMOSYS model* |
| Command line | `esfex import osemosys MODEL -o PROJECT.esfexp [--options FILE]` |
| Python | `esfex.api.importers.import_osemosys(source, dest, options=...)` |

## What Is Translated

Each region is one ESFEX system (or all regions are one system, point 2). Each electricity fuel of a region is one node.

| OSeMOSYS | ESFEX |
|---|---|
| A fuel with a demand of its own (`SpecifiedAnnualDemand`), and a fuel feeding it through an electricity-to-electricity technology | An electricity node, with the fuel's hourly demand |
| A technology from one electricity fuel to another, working both ways (one mode each way) | A line between the two nodes: by default a controllable link (a converter at each end and a DC line) |
| A technology from one electricity fuel to another, working one way (transmission and distribution losses) | A loss stage: its two fuels are one node, whose demand after the stage is divided by the stage's efficiency |
| `TradeRoute` of an electricity fuel | A link between the two regions' systems, or a line inside one system |
| A technology producing electricity | Existing units from its `ResidualCapacity` and, where OSeMOSYS may build it, a candidate technology of the master |
| A storage charged and discharged with electricity | A battery technology: existing (`ResidualStorageCapacity`) or a candidate (`CapitalCostStorage`), with the power and efficiencies of its technologies, `StorageLevelStart` as its initial state of charge and `MinStorageCharge` as 1 − its depth of discharge |
| A storage charged with water (a dam) | The reservoir of the plant that discharges it; its inflow is what the technologies supplying the water give |
| `EmissionsPenalty` of CO2 | The CO2 price |
| `AnnualEmissionLimit` of CO2 | The CO2 budget |
| `REMinProductionTarget` | The renewable target |
| `ReserveMargin` | The reserve margin |
| `TotalAnnualMax/MinCapacityInvestment`, `TotalAnnualMinCapacity` | [Custom constraints](custom-constraints.md) of the master, year by year |
| `TotalAnnualMaxCapacity` | The candidate's investment limit |

A fuel's price is the variable cost of the technologies that supply it (extraction, imports), followed down their chain; its CO2 factor is what those technologies emit per unit of fuel. A technology whose CO2 per MWh differs from that of the others burning the same fuel burns a fuel of its own.

Not translated, and named in the report: the technologies, fuels, storages and trade routes of other sectors; the electricity used by another sector (its amount is decided by OSeMOSYS's own solution); activity limits (`TotalTechnologyAnnualActivityUpperLimit` and the like, as ESFEX has no limit on a technology's output over a year); `ModelPeriodEmissionLimit`; emissions other than CO2. Translated with a difference, and named: yearly paths that ESFEX holds as one value (costs, CO2 price, reserve margin, the cap and the target), `CapacityOfOneTechnologyUnit` (ESFEX builds any size), `DiscountRateIdv` and `DepreciationMethod` (ESFEX pays annuities at one rate), and candidates without a limit in OSeMOSYS.

### Units

OSeMOSYS has no units. The importer takes the activity unit (`energy_unit`), the currency (`currency_unit`) and the emission unit (`emission_unit`) from the options; the activity unit starts from what `CapacityToActivityUnit` suggests (31.536 per GW-year: PJ; 8.76: TWh). A technology's capacity unit is what its `CapacityToActivityUnit` makes of the activity unit: with PJ and 31.536, GW.

### Costs

OSeMOSYS's `CapitalCost`, `FixedCost` and `VariableCost` go to ESFEX's investment cost, fixed O&M and variable O&M of each unit and candidate. The cost of a line technology is the corridor's: the overnight cost whose annuity over ESFEX's 40 years of transmission equals OSeMOSYS's annuity over the technology's life. A technology without an input fuel that is not renewable (a backstop, a nuclear plant given as such) carries its variable cost as its fuel cost.

### Time

ESFEX runs every hour. Each hour of a year takes the value of its timeslice and each timeslice keeps its energy. With OSeMOSYS's structure (`SEASON`, `DAYTYPE`, `DAILYTIMEBRACKET` and the `Conversionls`, `Conversionld`, `Conversionlh` maps), the seasons follow one another from 1 January, each as many whole days as its share of the year (or from the dates you give); the days of each day type are spread evenly through the season and the brackets follow one another within each day. Without that structure, or with your own, an hour map (a CSV of 8760 rows, the timeslice of each hour) decides. Your own hourly profiles of demand or availability can shape the hours of each timeslice.

The project holds every year of the model between the first and the last years you choose, and a year the model lacks is interpolated (or repeated). Demand, availability and existing capacity keep each year's value.

Run the project with as many years as it holds: the import ends with the command, `esfex run -c config.yaml --years N`. Custom constraints name their years, and ESFEX's default horizon is 25 years.

## The Import Window

**File → Import from Another Tool...** asks first for the tool (*OSeMOSYS model*) and the model's file; for a CSV folder, pick one of its files. **Next** reads the model and opens the import window.

The window shows what it holds: regions, years, timeslices and how their hours are found, the electricity nodes, and the technologies of other sectors. If otoole cannot read the model with OSeMOSYS's standard parameter list, the window asks for the model's own otoole configuration. Each friction point is then a field, grouped in tabs, filled with its starting value. **Preview** translates the model without writing anything and shows the report; **Import** writes the project, after which ESFEX can open it.

The starting values follow the model where it gives one (its electricity fuels, its units, its discount rate, its CO2 cap and target, its links) and ESFEX's own defaults for a new system otherwise.

### Friction Points

| # | Option | Choices (start value first) | Why it is a choice |
|---|---|---|---|
| 1 | `config` | OSeMOSYS's standard, a YAML file | otoole needs the model's parameter list |
| 2 | `regions`, `region_list` | `systems`, `one_system`; all regions | Each region can be a system with its own policies, or a node of one system |
| 3 | `electricity_fuels` | the detected fuels | Which fuels are electricity |
| 4 | `energy_unit`, `currency_unit`, `emission_unit` | from `CapacityToActivityUnit` (else `PJ`), `M$`, `Mt` | OSeMOSYS has no units |
| 5 | `timeslices`, `hour_map` | `structure`, `hour_map` | Which hours each timeslice covers |
| 6 | `season_starts` | one after another from 1 January | OSeMOSYS does not place its seasons in the year |
| 7 | `demand_profiles`, `availability_profiles` | none | Hourly shapes inside each timeslice |
| 8 | `first_year`, `last_year`, `missing_years` | the model's; `interpolate`, `repeat` | The horizon, and the years between two model years |
| 9 | `yearly_costs` | `first`, `mean` | ESFEX holds one investment and O&M cost per technology |
| 10 | `price_growth` | `fitted`, `none` | ESFEX grows a fuel's price at one rate: the one joining the first and last years' prices |
| 11 | `electric_links` | both ways: `line`; one way: `stage` | Each electricity-to-electricity technology is a line or a loss stage |
| 12 | `line_model` | `link`, `ac` | OSeMOSYS lines have no impedance; an AC line gets a nominal reactance |
| 13 | `line_losses` | `efficiency`, `none` | A link loses half of the technology's loss at each converter |
| 14 | `downstream_plants` | `upstream`, `skip` | A plant after a loss stage (rooftop solar) is in the stage's node, without its loss |
| 15 | `coordinates` | a grid | OSeMOSYS has no geography; a CSV gives each node's latitude and longitude |
| — | `corridor_cost` | `cheapest`, `mean`, `dearest` | OSeMOSYS prices each line technology, ESFEX each node; a corridor costs the dearer of its two nodes |
| — | `investment_zones` | `0` | The master of a large model is faster with zones |
| 16 | `technologies`, `backstop` | from `RETagTechnology` and the input fuel; none | Type (renewable or not) and fuel of each technology producing electricity; a backstop is left out and its demand is shed at ESFEX's cost of shedding load |
| 18 | `residual_capacity` | `tranches`, `one_unit` | Each step of the `ResidualCapacity` trajectory is a unit that retires by age the year it ends; a step that starts later enters service in that year (`in_service_year`) |
| 19 | `mode` | `electric`, `first` | An ESFEX unit has one way of producing: the cheapest mode that produces electricity, or the first of them |
| 20 | `availability_factor` | `multiply`, `ignore` | OSeMOSYS limits a year's output with it; ESFEX multiplies every hour's availability |
| 21 | — | | See `backstop` (point 16) |
| 22 | `accumulated_demand` | `flat`, `skip` | Demand without a timeslice profile |
| — | `unlimited_factor` | `1.0` | ESFEX needs a finite investment limit where OSeMOSYS sets none: the peak demand (for a variable renewable, what covers the year's demand at its mean availability) times this factor |
| 23 | `fuel_price`, `fuel_prices` | `cheapest`, `mean`, `dearest`, `user`; none | Which supplier prices a fuel, or your own price per MWh |
| 24 | `non_fuel_om_adder` | `false`, `true` | `VariableCost` is already the whole variable cost; ESFEX's 60, 55, 60 and 20 $/MWh would charge it twice |
| 25 | `load_shedding_cost` | `50000` $/MWh | OSeMOSYS has no load shedding |
| 26 | `curtailment_cost` | `20` $/MWh | OSeMOSYS does not charge curtailment |
| 27 | `discount_rate` | the first region's | ESFEX discounts at one rate per system |
| 29 | `water_storage` | `reservoir`, `skip` | A storage charged with water is a reservoir, or its plant runs without storage |
| 30 | `co2_cap`, `co2_cap_value`, `co2_violation_price` | `strictest`, `first`, `off`, `value`; `500` $/t | ESFEX has one yearly CO2 budget, and it is soft: what goes over it costs this price |
| 31 | `co2_emission` | the emission named CO2 | ESFEX accounts for CO2 only |
| 32 | `target_re_penetration`, `min_annual_increment`, `max_annual_increment` | the last year's `REMinProductionTarget` (else `0`, off), `0`, `1` | With the last year's value, each year's `REMinProductionTarget` is asked for in its year (`target_re_penetration_by_year`); another value is asked for in the last year only |
| 33 | `reserve_margin` | `largest`, `first` | With a `ReserveMargin` on a fuel tagged by `ReserveMarginTagFuel`, ESFEX's adequacy rule is on (`planning_reserve`) with that margin every year; without one it is off |
| 34 | `investment_limits` | `constraints`, `off` | Yearly investment limits as custom constraints of the master |
| 35 | `capacity_limits` | `model`, `off` | ESFEX limits a candidate's build over the horizon: the last year's `TotalAnnualMaxCapacity` less the existing capacity |
| 37 | `max_annual_investment`, `max_curtailment_ratio`, `reserve_static_ratio`, `inertia` | `20e9` (`null`: no budget), `0.05`, `0.15`, `off` | ESFEX policies that OSeMOSYS does not have |

Points 17 (existing and candidate capacity: both come from the model), 28 (electric storage) and 36 (activity limits, left out) are rules, not choices.

## The Report

The import returns, and the window and the command show:

- **created**: the systems, nodes, units, candidate technologies, batteries, reservoirs, lines, links, custom constraints and links between systems written;
- **technologies**: each technology's role (generator, line, stage, storage, supply, other sector) and its ESFEX type and fuel;
- **not imported** and **imported with a difference**: one entry per element, with its OSeMOSYS set or parameter, its name, a stable reason code (`backstop`, `unlimited`, `loss_stage`, `co2_price_path`, ...) and a message;
- **settings**: every ESFEX setting the import wrote;
- **options**: the options used;
- **run**: the command that runs the project with all its years.

## Reproducing OSeMOSYS's Problem

To compare ESFEX with OSeMOSYS on the same model, switch off what OSeMOSYS does not have:

```yaml
# import options, not a configuration (docs-test: skip)
curtailment_cost: 0
max_annual_investment: null
max_curtailment_ratio: 1.0
reserve_static_ratio: 0
co2_violation_price: 10000   # the CO2 cap almost firm
inertia: "off"
```

What remains differs by construction: ESFEX runs every hour where OSeMOSYS runs timeslices, the master plans with representative and critical days, and costs are annuities at one rate instead of OSeMOSYS's depreciation and salvage value. On a two-node test model (three years, eight timeslices, gas, wind, solar, a line and a battery), solved by OSeMOSYS (its MathProg model, written out by GLPK and solved by HiGHS) and, imported with the options above and ESFEX's adequacy rule on at 1.0, by ESFEX, the plans were close: in the third year 1153 MW of solar against 1165 MW and 639 MW of wind against 664 MW. ESFEX added 326 MW of gas turbines that OSeMOSYS does not build, as its adequacy asks firm capacity for each node's peak, and emitted 4 to 12 % more CO2.

## From the Command Line

```bash
# What the model holds, which friction points concern it, its starting options
esfex import osemosys model.txt --inspect --json > inspect.json

# Import with the starting options
esfex import osemosys model.txt -o case.esfexp

# A model with its own otoole configuration, and your own options
esfex import osemosys model_csv/ --otoole-config config.yaml -o case.esfexp --options import.yaml
```

An options file:

```yaml
# import options, not a configuration (docs-test: skip)
regions: one_system
energy_unit: PJ
line_model: ac
season_starts: {1: "01/12", 2: "01/06"}   # the seasons of the SEASON set
technologies:
  NUCLEAR: {type: Non-renewable, fuel: Uranium}
backstop: [BACKSTOP1]
fuel_prices: {GAS: 25.0}                  # $ per MWh of fuel
```

`--json` writes one JSON object (schema `esfex.import-osemosys/1`). On an error, `errors[0].code` names it: `missing_file`, `unreadable`, `bad_config`, `missing_dependency`, `empty`, `no_timeslices`, `no_demand`, `bad_hour_map`, `bad_profiles`, `bad_coordinates`, `bad_options`, `missing_dest`, `invalid_project`.

## From Python

```python
from esfex.api.importers import import_osemosys, inspect_osemosys, OsemosysImportOptions

ins = inspect_osemosys("model.txt")
opt = OsemosysImportOptions.from_dict({**ins.options, "line_model": "ac"})
report = import_osemosys("model.txt", "case.esfexp", options=opt)
print(report.run)
for note in report.approximated:
    print(note.component, note.name, note.code, note.message)
```

`dry_run=True` translates without writing the project (the window's preview).
