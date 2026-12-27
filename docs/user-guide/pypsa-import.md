# Importing a PyPSA Network

ESFEX reads a [PyPSA](https://pypsa.org) network (a netCDF `.nc` or HDF5 `.h5` file, or a folder of PyPSA CSV files) and writes it as an ESFEX project (`.esfexp`). Each PyPSA component is translated by one rule. What has no ESFEX counterpart is named in a report instead of being dropped without a word, as the [Grid Builder](../workflows/grid-auto-mapping.md) reports what it could not map.

Where the two models differ and more than one translation is reasonable (the *friction points* below), the choice is yours: the Studio's import window, the `esfex import pypsa` command and the Python API take the same options.

| Where | How |
|---|---|
| Studio | **File → Import from Another Tool...**, tool *PyPSA network* |
| Command line | `esfex import pypsa NETWORK -o PROJECT.esfexp [--options FILE]` |
| Python | `esfex.api.importers.import_pypsa(source, dest, options=...)` |

## What Is Translated

One ESFEX system holds the network. Each electric bus becomes one node.

| PyPSA | ESFEX |
|---|---|
| `Bus` of carrier AC or DC | A node holding one bus (`x`, `y` as longitude and latitude; `v_nom` as kV) |
| `Load` | The node's hourly demand |
| `Generator` | An existing unit with its availability profile (`p_max_pu`). The part PyPSA may still build (up to `p_nom_max`) is a candidate technology of the master, one per carrier |
| `Generator` of carrier `load` | PyPSA-Eur's load shedding: its cost per MWh (`marginal_cost / sign`) becomes ESFEX's cost of shedding load |
| `StorageUnit` with inflow | A hydro unit with a reservoir |
| `StorageUnit` without inflow | A battery (`max_hours × p_nom` of energy); pumped hydro can also be a reservoir with a pump (point 23) |
| `Store` on its own bus, with one charging and one discharging `Link` to an electric bus | A battery (the pattern of PyPSA-Eur's batteries and hydrogen storage) |
| `Line`, `Transformer` | Lines and transformers, impedance on ESFEX's 100 MVA base. Extendable ones make their corridors expandable |
| `Link` between an AC and a DC bus | An AC/DC converter |
| `Link` between two AC buses (HVDC) | A DC bus beside each end, a converter at each end and a DC line, which grows with its corridor |
| `GlobalConstraint` on CO2 (`primary_energy`, `co2_emissions`, `<=`) | The system's CO2 budget |

Not translated, and named in the report: buses of other carriers (heat, gas, hydrogen) with what is on them, links with more than two buses, other global constraints, `max_growth` of carriers, shunt impedances. Translated with a difference, and named: time-varying marginal costs (their mean), quadratic and shut-down costs (left out), one-way links (ESFEX's converters carry power both ways), the phase shift of transformers, their tap ratio (taken as 1), `standing_loss` of storage, and branches that ESFEX may expand although PyPSA may not (both of their nodes allow transmission investment).

### Costs

PyPSA charges each MW a periodic cost: `capital_cost`, or the annuity of `overnight_cost`. In a single-period network that cost covers the modelled snapshots; in a multi-period network it is per year. ESFEX charges an overnight cost paid as annuities. The importer writes the overnight cost whose annuity at the project's discount rate and the asset's lifetime equals PyPSA's cost per year:

$$
C_\text{overnight} = \frac{C_\text{PyPSA} / \text{years}}{\text{CRF}(r, L)}
$$

so a one-year ESFEX run pays what PyPSA charges. Transmission is charged over 40 years. A branch's `fom_cost` is added to the cost of its extension (ESFEX's corridors have no O&M of their own).

### Time

Snapshots with a weighting are repeated to whole hours. The project holds one year of data; a run of several years repeats it without growth. A multi-period network gives one investment period (with its active assets, and the CO2 limits of that period); a stochastic network gives one scenario.

## The Import Window

**File → Import from Another Tool...** asks first for the tool (*PyPSA network*) and the network's file; for a CSV folder, pick one of its files. **Next** reads the network and opens the import window.

The window shows what it holds: snapshots, electric buses, components, buses of other carriers, and whether the network is solved. Each friction point is then a field, grouped in tabs, filled with its starting value. **Preview** translates the network without writing anything and shows the report; **Import** writes the project, after which ESFEX can open it.

The starting values follow the network where it gives one (its discount rate, its load-shedding cost, its CO2 limit, its time step, its carriers) and ESFEX's own defaults for a new system otherwise.

### Friction Points

| # | Option | Choices (start value first) | Why it is a choice |
|---|---|---|---|
| 1 | `non_fuel_om_adder` | `false`, `true` | PyPSA's `marginal_cost` is the full variable cost; ESFEX's non-fuel O&M for gas, oil, diesel and biomass (60, 55, 60 and 20 $/MWh) would charge part of it twice |
| 2 | `co2_price` | `0` $/t | PyPSA carries a CO2 price inside `marginal_cost` |
| 3 | `discount_rate` | the network's, else `0.05` | Converts PyPSA's yearly cost to an overnight cost; a one-year run pays the same at any rate |
| 4 | `lifetime_generation`, `lifetime_storage`, `lifetime_converter` | `25`, `20`, `30` years | PyPSA's default lifetime is infinite |
| 5 | `curtailment_cost` | `20` $/MWh | PyPSA does not charge curtailment |
| 6 | `load_shedding_cost` | the network's, else `50000` $/MWh | From the network's load-shedding generators |
| 7 | `corridor_cost` | `cheapest`, `mean`, `dearest` | PyPSA prices each branch, ESFEX each node; a corridor costs the higher of its two nodes |
| 8 | `target_re_penetration`, `min_annual_increment`, `max_annual_increment` | `1.0`, `0.01`, `0.10` | PyPSA has no renewable target |
| 9 | `max_annual_investment` | `20e9`, `null` (no budget) | PyPSA has no investment budget |
| 10 | `reserve_margin` | `1.15` (at least `1.0`) | PyPSA has no adequacy constraint; the imported project keeps ESFEX's |
| 11 | `max_curtailment_ratio` | `0.05` (`1.0`: no cap) | PyPSA has no curtailment cap |
| 12 | `reserve_static_ratio` | `0.15` (`0`: none) | PyPSA has no static reserve |
| 13 | `co2_cap`, `co2_cap_value`, `co2_violation_price` | `network`, `off`, `value`; `500` $/t | ESFEX's CO2 budget is soft: what goes over it costs this price |
| 14 | `inertia` | `off`, `typical` | PyPSA has no inertia constants; `typical` gives each unit the Grid Builder's H for its fuel |
| 15 | `resolution` | `network`, `hourly` | The model's time step |
| 16 | `investment_period`, `scenario` | the first | ESFEX imports one of each |
| 18 | `carriers` | from the carrier's name and CO2 | Type (renewable or not) and fuel of each carrier's units; Sun, Wind and Water follow their availability profile |
| 19 | `existing_capacity` | `p_nom_min`, `p_nom`, `p_nom_opt` | What of an extendable element is installed; the rest up to `p_nom_max` is a candidate |
| 20 | `initial_age` | `build_year`, `zero` | Age at the start; a unit past its lifetime retires unless its life is extended. A generator or storage unit with a later `build_year` enters service in that year (`in_service_year`) |
| 21 | `unlimited_factor` | `1.0` | ESFEX needs a finite investment limit where PyPSA sets none: the system's peak demand (for a variable renewable, what covers the year's demand at its mean availability) times this factor |
| 22 | `unit_commitment` | `auto`, `on`, `off` | ESFEX applies minimum outputs and committable units only with unit commitment in the dispatch; `auto` turns it on when a unit has either |
| 23 | `pumped_hydro` | `battery`, `reservoir` | A storage unit without inflow |
| 24 | `max_dod` | `1.0` | PyPSA storage uses its whole range; ESFEX's batteries default to 0.9 |
| 25 | `losses` | `quadratic`, `pwl` (as PyPSA), `none` | PyPSA's dispatch is lossless unless asked for losses |
| 26 | `line_rating` | `s_max_pu`, `s_nom` | PyPSA-Eur's `s_max_pu` of 0.7 stands in for N-1 security |
| 27 | `investment_zones` | `0` | The master of a large network is faster with zones |

Point 17 (the horizon) is a notice only: see [Time](#time).

## The Report

The import returns, and the window and the command show:

- **created**: the nodes, buses, units, batteries, branches, converters and candidate technologies written;
- **carriers**: each carrier's ESFEX type and fuel;
- **not imported** and **imported with a difference**: one entry per element, with its PyPSA component, name, a stable reason code (`sector_bus`, `unlimited`, `corridor_cost`, ...) and a message;
- **settings**: every ESFEX setting the import wrote (the key and its value);
- **options**: the options used.

## Reproducing PyPSA's Problem

To compare ESFEX with PyPSA on the same network, switch off what PyPSA does not have:

```yaml
# import options, not a configuration (docs-test: skip)
non_fuel_om_adder: false
co2_price: 0
curtailment_cost: 0
target_re_penetration: 0
max_annual_investment: null
reserve_margin: 1.0
max_curtailment_ratio: 1.0
reserve_static_ratio: 0
co2_violation_price: 10000   # the CO2 cap almost firm
inertia: "off"
losses: none
unit_commitment: "off"
max_dod: 1.0
```

What remains differs by construction: the imported project keeps ESFEX's adequacy (`reserve_margin` 1.0 still asks firm capacity and imports to cover each node's peak; the system's `planning_reserve: false` removes the rule), a battery builds one power for charging and discharging, and the master plans with representative and critical days. On a three-bus test network (one year at 3 h, solar, gas, a store battery, pumped hydro and a reservoir), ESFEX's plan, operated by PyPSA, cost 0.8 % more than PyPSA's optimum, which is the capital cost of the gas capacity ESFEX's adequacy added. Solar (1910 MW against 1905 MW) and battery energy (5000 MWh in both) matched.

## From the Command Line

```bash
# What the network holds, which friction points concern it, its starting options
esfex import pypsa elec_s_37.nc --inspect --json > inspect.json

# Import with the starting options
esfex import pypsa elec_s_37.nc -o europe.esfexp

# Import with your own options (a YAML or JSON mapping; a key left out keeps its start value)
esfex import pypsa elec_s_37.nc -o europe.esfexp --options import.yaml
```

An options file:

```yaml
# import options, not a configuration (docs-test: skip)
co2_price: 80
discount_rate: 0.07
reserve_margin: 1.0
max_annual_investment: null
losses: none
carriers:
  CCGT: {type: Non-renewable, fuel: Natural_gas}
```

`--json` writes one JSON object (schema `esfex.import-pypsa/1`). On an error, `errors[0].code` names it: `missing_file`, `unknown_format`, `unreadable`, `empty`, `no_electric_bus`, `bad_options`, `missing_dest`, `invalid_project`.

## From Python

```python
from esfex.api.importers import import_pypsa, inspect_pypsa, PypsaImportOptions

ins = inspect_pypsa("elec_s_37.nc")
opt = PypsaImportOptions.from_dict({**ins.options, "losses": "none"})
report = import_pypsa("elec_s_37.nc", "europe.esfexp", options=opt)
for note in report.approximated:
    print(note.component, note.name, note.code, note.message)
```

`dry_run=True` translates without writing the project (the window's preview). `network=` takes an already loaded `pypsa.Network`.
