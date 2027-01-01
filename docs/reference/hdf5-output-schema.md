# HDF5 Output Schema

The runner writes one HDF5 file per run, named `<config_stem>_<ddmmyyyy>_<HHMM>.h5` (for example `island_15012026_1030.h5`) in the output directory. Without a config path the system name replaces the stem. The file is created by `Orchestrator._initialize_hdf5()`, extended once per year by `_append_year_to_hdf5()`, and closed by `_finalize_hdf5()` (see `src/esfex/runner.py`).

## File Structure Overview

```
<config_stem>_<ddmmyyyy>_<HHMM>.h5
├── [Root Attributes]              # Metadata and subsystem layout
├── system_configuration/          # Static system definition (written once)
│   ├── generators/generator_{g}/  # Existing generators (attributes)
│   ├── batteries/battery_{b}/     # Existing batteries (attributes)
│   ├── nodes/                     # Node data (datasets + attributes)
│   ├── technologies/              # Investment technologies (if any)
│   ├── battery_technologies/      # Battery investment technologies (if any)
│   ├── fuel_price_growth/         # Fuel price growth of the fuels block (attributes)
│   ├── transmission_lines/        # Line geometry (if transmission_lines_geo is set)
│   └── fuel_routes/               # Fuel route geometry (if any)
├── summary_results/               # Per-year scalars (expandable datasets)
├── demand/
│   └── year_YYYY_base_demand      # Per-year demand
├── cost_breakdown/
│   └── year_YYYY/                 # Per-year cost components (attributes)
├── detailed_results/
│   └── year_YYYY_threshold_0/     # Per-year time series
│       ├── generation/            # Generator output
│       ├── gen_status/            # Units online (UC mode)
│       ├── gen_startup/           # Units started (UC mode)
│       ├── battery_charge/        # Charging power
│       ├── battery_discharge/     # Discharging power
│       ├── battery_soc/           # State of charge
│       ├── battery_spillage/      # Energy spillage
│       ├── battery_capacity_factor/
│       ├── battery_lcoe/          # LCOE of the year per node
│       ├── reservoir_level/       # Reservoir water level
│       ├── reservoir_spillage/    # Reservoir overflow
│       ├── reservoir_pump/        # Pump-back power
│       ├── electrolyzer_power/    # Electrolyzer power (if any electrolyzer)
│       ├── electrolyzer_h2/       # Hydrogen produced (if any electrolyzer)
│       ├── capacity_factor/       # Generator CF
│       ├── operating_cost/        # Generator hourly operating cost
│       ├── lcoe/                  # Generator LCOE of the year per node
│       ├── technology_selling_prices/ # Revenue analysis per generator
│       ├── primary_energy/        # Fuel supply chain results (if enabled)
│       ├── master_fuel_capacity/  # Fuel storage, routes and electrolyzers the master built (if any)
│       ├── n1_security/           # N-1 security results (if enabled)
│       ├── ac_power_flow/         # AC power flow verification of the DC dispatch (if enabled)
│       └── [datasets]             # Per-node and system-level time series
├── global/
│   ├── summary_results/           # Per-year scalars for the whole meta-network
│   ├── cost_breakdown/year_YYYY/  # Same attributes as /cost_breakdown
│   └── demand/year_YYYY_base_demand
├── inter_system/
│   └── detailed_results/
│       └── year_YYYY_threshold_0/
│           └── power_flow/{A}_to_{B}  # Multi-system runs only
├── master/                        # The master's operation on the days it models (development runs)
│   ├── days/                      # One row per modelled day: year, start_step, steps, weight, kind, date
│   └── year_YYYY/                 # generation/, battery_*/, reservoir_*/, curtailment, loss_load, demand
├── npv_retirements/               # Only when npv_retirement is on
├── mga/                           # Only when MGA / SPORES is enabled
├── diagnostics/
│   ├── warnings/                  # The run's warnings, grouped by kind
│   └── master/                    # Binding constraints, duals, paid slacks per master solve
│       ├── year_YYYY/{binding,top,slacks}
│       └── all/{binding,top,slacks}   # Perfect foresight: rows over the whole horizon
└── plugins/{name}/                # Optional, written by plugins in post_year
```

A group can be present and empty, for example the battery groups in a run without batteries. Groups and datasets marked "if" are only written when the corresponding result exists.

## Root Attributes

| Attribute | Type | Description |
|-----------|------|-------------|
| `creation_date` | string | ISO 8601 creation timestamp |
| `num_nodes` | int | Number of network nodes (all systems merged) |
| `num_years` | int | Number of years simulated (the `years` argument of `run()`; 1 in unit-commitment mode) |
| `export_type` | string | `"incremental_results"` |
| `temporal_resolution_hours` | int | Time step (hours) |
| `simulation_mode` | string | `"development"` or `"unit_commitment"` |
| `planning_mode` | string | `development` runs: `master_problem.planning_mode` (`"perfect_foresight"` or `"myopic"`) |
| `checkpoint` | string | Myopic `development` runs: file name of the [checkpoint](#checkpoint-of-a-myopic-run) next to this file |
| `years_range` | string | `"YYYY-ZZZZ"`, first and last simulated year |
| `esfex_version` | string | ESFEX version that wrote the file |
| `solver` | string | `solver.name` of the run |
| `config_file` | string | Absolute path of the configuration file (`""` for a run started without one) |
| `num_systems` | int | Number of systems in the meta-network |
| `subsystem_names` | string[] | System names, in node order |
| `subsystem_offsets` | int[] | First node index of each system |
| `subsystem_node_counts` | int[] | Number of nodes of each system, without its development zones |
| `zone_node_subsystem` | int[] | Runs with [development zones](../user-guide/development-zones.md) only: the system of each zone node, as its index in `subsystem_names`. The zone nodes come after every system's nodes, in this order |
| `export_complete` | bool | `True` once the run finished and the file was finalized |
| `last_update` | string | ISO 8601 timestamp of the last year written |
| `export_timestamp` | string | ISO 8601 timestamp of finalization |

`esfex_version`, `solver`, `config_file`, `planning_mode` and `checkpoint` are missing in files written before ESFEX 0.4.

The `subsystem_*` attributes are written for single-system runs too. Readers use them to slice a system's nodes out of the global node axis.

---

## system_configuration/

Static system configuration stored once at file creation, from the merged operational system. It describes the units that exist in the configuration; investment candidates are listed under `technologies/` and `battery_technologies/`, not under `generators/`. Attribute `discount_rate`: the run's, which the annuities of the [LCOE](#lcoe) use.

### system_configuration/generators/generator_{g}/

One group per configured generator, with every field of `GeneratorConfig.model_dump()` as an attribute (`name`, `type`, `fuel`, `rated_power`, `invest_cost`, `life_time`, `initial_age`, ...). Group attribute `num_generators` on `generators/`.

Strings, ints, floats and bools are stored as-is. Every other value (lists, dicts, `None`) is stored as its Python `str()`. Per-node lists therefore come back as strings such as `"[20.0, 0.0, 0.0]"`; parse them with `ast.literal_eval`.

### system_configuration/batteries/battery_{b}/

Same encoding, from `BatteryConfig.model_dump()`. Group attribute `num_batteries`.

### system_configuration/nodes/

| Content | Kind | Description |
|---------|------|-------------|
| `num_nodes` | attribute | Number of nodes |
| numeric node fields (`nodes_connections`, `losses`, `reserve_static`, ...) | datasets | Numeric lists from `NodesConfig.model_dump()` |
| other node fields (`node_names`, `node_coordinates`, ...) | attributes | Stored as `str()` |
| `latitude`, `longitude` | datasets | Node coordinates (0.0 where missing), when `node_coordinates` is set |
| `name` | dataset (string) | `node_names`, or the coordinate labels |

### system_configuration/technologies/technology_{i}/

Attributes `key`, `name`, `type`, `fuel`, `invest_cost`, `lead_time` (years of construction), `lifetime` (years; the period its investment is annuitised over), the operating costs `fuel_cost`, `fixed_cost`, `maintenance_cost` and `start_up_cost` (string-encoded per-node lists) and `color` (if set). Group attribute `num_technologies`. The operating costs are those of the units the master builds from the technology, which have no group under `generators/`; files written before they were recorded lack them.

### system_configuration/battery_technologies/battery_technology_{i}/

Attributes `key`, `name`, `invest_cost_power`, `invest_cost_energy`, `lead_time`, `lifetime`, `maintenance_cost`, `fixed_cost` (string-encoded per-node lists) and `color` (if set). Group attribute `num_battery_technologies`.

### system_configuration/fuel_price_growth/

Attribute `base_year` (the run's first year, which the `fuels` prices hold for) and one attribute per fuel of the `fuels` block, named after the fuel, with its `price_growth_rate`. The dispatch charges a unit burning that fuel `fuel_cost × (1 + rate)^(year − base_year)`; the financial analysis values fuel the same way. Files written before this group existed value fuel at the flat `fuel_cost`.

### system_configuration/transmission_lines/line_{i}/

Attributes `line_id`, `from_node`, `to_node`, `capacity_mw`; dataset `waypoints` `(k, 2)` of `[latitude, longitude]` if the line has waypoints. Group attribute `num_lines`.

### system_configuration/fuel_routes/route_{i}/

Attributes `route_id`, `from_node`, `to_node`, `distance_km`; dataset `waypoints` `(k, 2)` if present. Group attribute `num_routes`. Only in runs with the fuel model on (`enable_primary_energy`, and fuel sources or entry points), which are the ones with fuel flows.

---

## summary_results/

Expandable arrays that grow as each year completes. One row per simulated year.

| Dataset | Shape | Type | Description |
|---------|-------|------|-------------|
| `year` | (num_years,) | int | Simulation year |
| `threshold` | (num_years,) | int | Always 0 |
| `feasible` | (num_years,) | int | 1 if feasible, 0 if not |
| `total_cost` | (num_years,) | float | Total annual cost ($) |
| `renewable_penetration` | (num_years,) | float | RE share (0-1): renewable over total generation of the year, energy-weighted; battery discharge is neither |
| `co2_emissions` | (num_years,) | float | Annual CO2 (tonnes) |
| `loss_of_load` | (num_years,) | float | Total unserved energy (MWh) |
| `transmission_losses` | (num_years,) | float | Energy lost on the lines (MWh): by the DC loss model, or by the AC formulation in the ACOPF modes; 0 in DC without a loss model (`loss_model: none`) |

Energy and CO2 totals here and in the scenario attributes below are sums of the per-step rates times `temporal_resolution_hours`, so they are MWh and tonnes at any time step.
| `n1_security_cost` | (num_years,) | float | Cost of N-1 security ($): objective with N-1 minus objective without it, with `n1_security.compute_security_cost: true`; 0 otherwise. The shortfall penalty alone is `n1_security_shortfall_cost` in `cost_breakdown/` |

---

## demand/

### demand/year_YYYY_base_demand

| Property | Value |
|----------|-------|
| Shape | (hours, num_nodes) |
| Type | float32 |
| Units | MW |
| Description | Gross demand of the year: base demand from the demand files, plus EV demand when EV optimisation is off. Rooftop solar is not subtracted |

Despite the name, this is the same total demand array as `detailed_results/.../demand`, but always written as `(hours, num_nodes)`.

---

## cost_breakdown/

Granular decomposition of the annual system cost into the components below; `total` is the sum of every entry except `pe_electrolyzer_cost`, `v2g_compensation` and `operating_budget_excess` (reporting entries). Each year's costs are stored as attributes on a `/cost_breakdown/year_YYYY/` group, summed over the rolling-horizon windows. Each window counts only its committed steps (the overlap tail is solved again by the next window); costs with no time step (investment annuities, CO2-budget slack) count for the committed share of the window.

This group is present when the optimizer exports per-component cost data. The [Financial Analysis](../api/models-financial-analysis.md) module reads this group directly; when it is absent, costs are recalculated from generation output and system configuration.

### cost_breakdown/year_YYYY/ (Attributes)

| Attribute | Type | Units | Description |
|-----------|------|-------|-------------|
| `fuel_cost` | float | $ | Fuel consumption cost |
| `fixed_om_cost` | float | $ | Fixed O&M of the generators and batteries in service ($/MW·yr × MW, prorated to the simulated hours), whether or not they run |
| `maintenance_cost` | float | $ | Variable maintenance cost |
| `startup_cost` | float | $ | Generator startup cost |
| `battery_maintenance_cost` | float | $ | Battery O&M cost |
| `battery_degradation_cost` | float | $ | Battery degradation cost |
| `load_shedding_cost` | float | $ | Cost of unserved energy |
| `curtailment_cost` | float | $ | Renewable curtailment penalty |
| `reserve_static_cost` | float | $ | Static reserve deficit penalty |
| `reserve_dynamic_cost` | float | $ | Dynamic reserve deficit penalty |
| `co2_emission_cost` | float | $ | Carbon emission cost |
| `fre_penetration_cost` | float | $ | RE penetration shortfall penalty |
| `inertia_cost` | float | $ | System inertia deficit penalty |
| `soc_violation_cost` | float | $ | End-level shortfalls: the batteries' year-end SOC floor (BAT-5) and the reservoirs' end target (HYD-7) |
| `v2g_compensation` | float | $ | V2G payment to EV owners: a transfer between agents, reported only, not part of `total` |
| `electrolyzer_cost` | float | $ | Electrolyzer variable and water cost, and the window's share of its fixed O&M |
| `converter_cost` | float | $ | AC/DC converter cost |
| `spillage_cost` | float | $ | Battery spillage penalty |
| `reservoir_spillage_cost` | float | $ | Reservoir overflow penalty |
| `demand_shift_cost` | float | $ | Demand shifting cost |
| `rooftop_curtailment_cost` | float | $ | Rooftop solar curtailment penalty |
| `pe_supply_cost` | float | $ | Cost of the fuel used: what was bought, plus what the tanks gave and less what they took at the fuel price |
| `pe_loss_cost` | float | $ | Primary energy loss-of-supply penalty |
| `pe_excess_cost` | float | $ | Primary energy excess penalty |
| `pe_transport_cost` | float | $ | Primary energy transport cost |
| `pe_investment_cost` | float | $ | Always 0: fuel storage and transport are built (and charged) by the master problem |
| `pe_electrolyzer_cost` | float | $ | The electrolyzers' cost (`electrolyzer_cost`) when their hydrogen fills the primary-energy `Hydrogen` tank, 0 otherwise. The same money as `electrolyzer_cost`, not an extra cost: do not add both |
| `n1_security_shortfall_cost` | float | $ | N-1 security shortfall penalty |
| `line_flow_cost` | float | $ | Flow cost of lines with a `cost_per_mw_km` (inter-system links: length × `cost_per_mw_km` × MWh carried) |
| `operating_budget_excess` | float | $ | Operating spending above the dispatch's operating budget (`max_annual_operating_cost` or, with `budget_scope: total`, what the plan's investment left of `max_annual_investment`; COST-1). Money already in `fuel_cost`, `maintenance_cost`, `fixed_om_cost` and the primary-energy fuel costs, not an extra cost: not part of `total`. 0 without an operating budget |
| `operating_budget_penalty` | float | $ | Penalty on that excess (1000 $ per $; `penalties.investment_budget_violation` per $ for the budget the plan leaves), part of `total` |
| `re_growth_cap_cost` | float | $ | Renewable energy above the growth cap of the dispatch that could not be curtailed (RE-2), at the higher of `loss_of_load` and the RE shortfall price; part of `total`. 0 without a cap |
| `total` | float | $ | Objective value of the dispatch, the sum of the other entries (without the price of the fuel tanks' end levels, PE-5f, which is no cost). Reporting-only entries, `pe_electrolyzer_cost` (a view of `electrolyzer_cost`), `v2g_compensation` (a transfer) and `operating_budget_excess` (money already in the costs), are not part of it |

### Reading Cost Breakdown

```python
import h5py

with h5py.File("island_15012026_1030.h5", "r") as f:
    if "cost_breakdown" in f:
        for year_key in sorted(f["cost_breakdown"].keys()):
            attrs = dict(f[f"cost_breakdown/{year_key}"].attrs)
            print(f"{year_key}: total=${attrs['total']:,.0f}")
            print(f"  Fuel: ${attrs['fuel_cost']:,.0f}")
            print(f"  CO2:  ${attrs['co2_emission_cost']:,.0f}")
```

---

## detailed_results/year_YYYY_threshold_0/

Full time-series results for each year. The `threshold_0` suffix is fixed.

Node axes are at node level: when the operational network has buses that differ from the nodes, bus results are aggregated to nodes before writing (sum for quantities, `gen_status` included (units online); max for `nodal_electricity_prices` and `voltage_angle`). `voltage_magnitude` and `reactive_generation` stay at bus level.

### Attributes (Per-Year Metadata)

| Attribute | Type | Description |
|-----------|------|-------------|
| `year` | int | Simulation year |
| `threshold` | int | Always 0 |
| `feasible` | bool | Feasibility flag |
| `total_cost` | float | Total annual cost ($) |
| `renewable_penetration` | float | The year's RE share: renewable over total generation, energy-weighted over the dispatch windows (committed steps) |
| `co2_emissions` | float | Annual CO2 emissions (tonnes) |
| `solve_time` | float | Total solve time (seconds) |
| `total_generation` | float | Total energy generated (MWh) |
| `total_demand` | float | Total energy demand (MWh) |
| `load_shed` | float | Total unserved energy (MWh) |
| `transmission_losses` | float | Energy lost on the lines (MWh), the sum of `line_losses` × `temporal_resolution_hours` |
| `failed_windows` | int[] | Dispatch windows of the year that failed to solve (1-based; empty when all solved). Their steps are NaN in every time series of the year, and the totals above add up the other steps |
| `dispatched_steps` | int | Steps of the year with a dispatch: the steps the totals cover |
| `year_steps` | int | Steps in the year |
| `master_re_target` | float | RE penetration target the dispatch used this year: the master's target of the year, capped at what the year's fixed plan can deliver (the master's own target can be higher); 0 in a year without a target. In a multi-system run the dispatch has a target per system, and this is their mean weighted by each system's demand |
| `master_re_target_systems` | str[] | Multi-system runs only: the systems, in the order of `master_re_target_by_system` |
| `master_re_target_by_system` | float[] | Multi-system runs only: each system's own RE target the dispatch used this year (its own, as configured, capped at what the plan can deliver); `master_re_target` is their demand-weighted mean |
| `operating_budget` | float | The year's operating budget of the dispatch ($): `max_annual_operating_cost` or, with `budget_scope: total`, what the capital the plan pays that year leaves of `max_annual_investment` (COST-1). Written only with a budget |
| `re_growth_cap_systems` | str[] | Only with a growth cap in the dispatch (`development` runs, `max_annual_increment` below 1; RE-2): the systems, in the order of the four attributes below |
| `re_growth_cap` | float[] | Renewable generation over demand each system may reach in the year: `re_growth_cap_anchor` + its `max_annual_increment` |
| `re_growth_cap_anchor` | float[] | The share the cap is measured from: what the dispatch of the year before reached (the first year: the initial share; a year whose previous one was not dispatched: the plan's share of that year) |
| `re_demand_share` | float[] | Renewable generation over demand the year's dispatch reached (committed steps) |
| `re_growth_cap_over` | float[] | Renewable energy above the cap that could not be curtailed (MWh) |
| `dispatch_line_loss_excess` | float | Share by which the lines lose more than the loss of their flows (`r F²`, or `λ·F` with `loss_model: linear`) over the year's dispatch windows, look-ahead steps included: `(lost − of the flows) / of the flows`. Written when the dispatch has line losses |
| `dispatch_line_loss_solves`, `dispatch_line_loss_windows` | int | Solves the windows took for their losses, and windows |
| `master_line_loss_excess`, `master_line_loss_solves`, `master_line_loss_windows` | float, int, int | The same for the master that planned this year (`windows` is 1), equal in every year of a perfect-foresight master. Not under MGA or Benders |

With `loss_model` `pwl` or `linear` a line can lose more than its flow does, see [Transmission Losses](../formulation/dc-power-flow.md#transmission-losses).

Investment and retirement decisions of the master problem for this year are stored as scalar attributes. Keys use 0-based technology, node and generator *indices*, not names:

| Pattern | Description |
|---------|-------------|
| `investment_tech_investment_power_{t}_{n}` | New capacity of technology `t` at node `n` (MW) |
| `investment_bat_tech_investment_power_{bt}_{n}` | New power of battery technology `bt` at node `n` (MW) |
| `investment_bat_tech_investment_capacity_{bt}_{n}` | New energy of battery technology `bt` at node `n` (MWh) |
| `investment_transfer_investment_{i}_{j}` | New transmission capacity between nodes `i` and `j` (MW); one key per pair of nodes, `i < j` |
| `investment_reservoir_investment_{g}_{n}` | Reservoir capacity added to generator `g` at node `n` (MWh) |
| `investment_converter_investment_acdc_{c}` | Capacity added to AC/DC converter `c` (MW) |
| `investment_converter_investment_freq_{c}` | Capacity added to frequency converter `c` (MW) |
| `retirement_gen_{g}` | Share (0-1) of existing generator `g`'s capacity (`rated_power` summed over nodes) retired by this year (capacity the master keeps by life extension counts as in service; a node where the NPV-based retirement retired it counts as retired) |

The node index `n` (and `i`, `j`) is always a node: when the master solves on buses (a one-node system with several buses, development zones), the buses of a node are summed onto it, and transmission built between two buses of the same node is not listed. Investments below 0.1 and retirement fractions below 0.01 are not written. Battery retirements are not exported. Technology indices follow `system_configuration/technologies/`; generator indices follow `system_configuration/generators/`; converter indices follow the system's `acdc_converters` and `freq_converters` lists.

### Dataset Naming

Datasets inside per-unit groups are named after the unit's `name`, with `/` replaced by ` - ` (so `Island/Solar PV` becomes `Island - Solar PV`). A name already used by another generator (or, in battery groups, another battery; in electrolyzer groups, another electrolyzer) gets a ` (1)`, ` (2)`, ... suffix: two units named `Gas` are written as `Gas` and `Gas (1)`. A unit has the same dataset name in every per-unit group (`generation/`, `lcoe/`, `technology_selling_prices/`, ...; `battery_soc/`, `battery_charge/`, ...). Readers that look up a unit's configuration by name (financial analysis, results charts) strip the suffix.

Each `generation/{name}` dataset carries the attributes `fuel` (declared fuel, `""` if none), `is_renewable` (the unit is of type `Renewable`, what the RE share counts as renewable), `shape`, `units` and `rated_power`: the unit's MW in service in the year, per node, the capacity the dispatch charges fixed O&M on. For an existing unit this is its rated power after the master's retirements and life extension (development runs), or, without a master, its rated power degraded with age and 0 past its `life_time`; for a unit the master built (see [Virtual Generator and Battery Datasets](#virtual-generator-and-battery-datasets)), its built capacity in service. `battery_discharge/{name}` carries the battery's discharge power in service the same way (not degraded; 0 past its `life_time` unless the master keeps it); for a battery the master built, its rated power (the master degrades the power it dispatches, but fixed O&M stays on the power built; older files hold the degraded power). The results dashboard, the results charts (installed capacity, reserve margin) and the financial analysis read it; for files written before this version, where only the units the master built carry it, they use the configured `rated_power` (`MaxDischargePower`) of the other units.

### Generation Data

#### generation/{generator_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | MW |
| Description | Generator output power per node per hour |

#### gen_status/{generator_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | units online (0..`num_units`; 0/1 for a single-unit plant) |
| Attributes | `num_units`: the generator's units per node (summed over the node's buses) |
| Description | Commitment status: units online. Written only in unit-commitment mode, and only for committed generators: a variable renewable (PV, wind, ocean) or a hydro unit, with or without a reservoir (see [GEN-1b](../formulation/operational-dispatch.md#gen-1-generator-capacity-limits)) has no dataset, and readers count it online whenever it generates. Files written before clustered unit commitment hold 0/1 and no `num_units` (read as one unit); files written before this rule also hold datasets for variable renewables, with status 0 and meaningless start-ups, and files written while reservoir hydro was committed hold its status |

#### gen_startup/{generator_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | units started (0..`num_units`) |
| Attributes | `num_units`, as on `gen_status` |
| Description | Units started per step. A start costs `start_up_cost / num_units`. Written only in unit-commitment mode, for the generators that have a `gen_status` dataset |

#### curtailment

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | MW |
| Description | Renewable curtailment summed over generators |

### Battery Data

#### battery_charge/{battery_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | MW |
| Description | Charging power |

#### battery_discharge/{battery_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | MW |
| Description | Discharging power |

#### battery_soc/{battery_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | MWh |
| Description | State of charge |

#### battery_spillage/{battery_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | MW |
| Description | Energy spillage (excess energy discarded) |

#### battery_capacity_factor/{battery_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | Fraction (0-1) |
| Description | Hourly discharge / rated discharge power |

#### battery_lcoe/{battery_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes,) |
| Type | float64 |
| Units | $/MWh discharged |
| Description | Levelised cost of the year, with the energy it buys to charge and the annuities of what the master built (see [LCOE](#lcoe)); NaN where it delivers nothing |

### Reservoir Data

#### reservoir_level/{generator_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | MWh-eq |
| Description | Reservoir water level at the start of each hour (like `battery_soc`) |

#### reservoir_spillage/{generator_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | MW-eq |
| Description | Uncontrolled water overflow |

#### reservoir_pump/{generator_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | MW |
| Description | Pump-back power consumed (demand-side load) |

### Electrolyzer Data

Written when the system has electrolyzers, one dataset per entry under `electrolyzers`, named by its `name` (or key).

#### electrolyzer_power/{electrolyzer_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | MW |
| Description | Electric power drawn by the electrolyzer (demand-side load) |

#### electrolyzer_h2/{electrolyzer_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | kg/h |
| Description | Hydrogen produced: power × 1000 × mean(`eff_at_rated`, `eff_at_min`) / `energy_per_kg_h2` |

### Master-Built Fuel Infrastructure

`master_fuel_capacity/` holds the capacity the master problem built and that is in service in the year, on top of the configured capacity: what the year's dispatch used. Written only when the master built any (primary energy on). The dispatch builds no fuel infrastructure, so `primary_energy/storage_investments` and `primary_energy/transport_investments` are no longer written.

| Dataset | Shape | Units | Description |
|---------|-------|-------|-------------|
| `storage/{fuel}` | (num_nodes,) | fuel units | Fuel storage built, per node |
| `transport/{fuel}` | (num_routes,) | units/day | Route capacity built, per `fuel_transport_routes` entry |
| `electrolyzer/{electrolyzer key}` | (num_nodes,) | MW | Electrolyzer power built (added to `rated_power`) |

Fuel names and electrolyzer keys are written as HDF5-safe names (`/` becomes ` - `, a clash gets a ` (1)` suffix), like the unit names of the per-generator groups.

### Investment Data

The dispatch builds nothing: in a `development` run the master's builds reach each year's dispatch as existing capacity, and the investments are the `investment_*` attributes of the scenario group (see [Attributes](#attributes-per-year-metadata) above). Files written by earlier versions may still hold the empty dispatch groups `gen_investment_power/`, `bat_investment_power/`, `bat_investment_capacity/`, `reservoir_invest_capacity/` and the `transfer_investment` dataset; current versions no longer write them.

### Performance Metrics

#### capacity_factor/{generator_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | Fraction (0-1) |
| Description | Hourly output / rated power |

#### operating_cost/{generator_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes, hours) |
| Type | float64 |
| Units | $/MWh |
| Description | Hourly operating cost per MWh, without investment (see [Operating cost](#operating-cost)). Files written before 0.5 hold it as `lcoe/` |

#### lcoe/{generator_name}

| Property | Value |
|----------|-------|
| Shape | (num_nodes,) |
| Type | float64 |
| Units | $/MWh |
| Description | Levelised cost of the year, investment included (see [LCOE](#lcoe)); NaN where it delivers nothing |

### System-Level Time Series

| Dataset | Shape | Type | Units | Description |
|---------|-------|------|-------|-------------|
| `demand` | (num_nodes, hours) | float32 | MW | Gross demand (same content as `/demand/year_YYYY_base_demand`, transposed); attribute `dimensions = "nodes x hours"` |
| `reserve_static` | (num_nodes, hours) | float64 | MW | The node's static reserve requirement held as free capacity anywhere in its system |
| `reserve_dynamic` | (num_nodes, hours) | float64 | MW | The node's dynamic reserve requirement held as free capacity anywhere in its system |
| `loss_of_reserve_static` | (num_nodes, hours) | float64 | MW | Static reserve deficit: the system's shortfall, split over its nodes in proportion to their requirement |
| `loss_of_reserve_dynamic` | (num_nodes, hours) | float64 | MW | Dynamic reserve deficit, split like the static one |
| `loss_load` | (num_nodes, hours) | float64 | MW | Load shedding |
| `CO2_emissions` | (num_nodes, hours) | float64 | tCO2/h | CO2 emission rate per step; × `temporal_resolution_hours` gives the tonnes emitted in the step |
| `voltage_angle` | (num_nodes, hours) | float64 | radians | Voltage angles (max over a node's buses). Absent with `acopf_soc`, `acopf_qc` and `acopf_sdp`, which do not determine them |
| `voltage_magnitude` | (num_buses, hours) | float64 | p.u. | Voltage magnitude, ACOPF modes only |
| `reactive_generation` | (generators, num_buses, hours) | float64 | MVAr | Reactive power, ACOPF modes only |
| `rooftop_generation` | (hours, num_nodes) | float64 | MW | Behind-the-meter rooftop solar, already subtracted from the demand sent to the model; diagnostic only |

The detailed `demand` is always `(num_nodes, hours)` and carries `dimensions = "nodes x hours"`. Files written before this attribute existed transposed it only when there were more hours than nodes; with more nodes than hours (for example a 24-hour unit-commitment run on a 72-node system) they kept `(hours, num_nodes)`. `esfex.io.exporter.demand_node_hours(dataset, n_hours)` reads either layout as `(num_nodes, hours)`, using the number of time steps (the length of `electricity_prices`) for old files; the results viewer and `load_results()` use it.

### Economic Data

| Dataset | Shape | Units | Description |
|---------|-------|-------|-------------|
| `electricity_prices` | (hours,) | $/MWh | Mean of the nodal prices over nodes |
| `electricity_prices_energy` | (hours,) | $/MWh | Energy component: same values as `electricity_prices` |
| `nodal_electricity_prices` | (num_nodes, hours) | $/MWh | Locational marginal prices (max over a node's buses; NaN in a step without a price: its window failed, or its solve gave no duals) |
| `nodal_electricity_prices_congestion` | (num_nodes, hours) | $/MWh | Congestion component: nodal price minus the energy component |

### Network Data

| Dataset | Shape | Units | Description |
|---------|-------|-------|-------------|
| `power_flow` | (num_nodes, num_nodes, hours) | MW | Flow from node i to node j, aggregated from bus-pair flows (all parallel lines summed); lines inside one node are dropped |
| `line_losses` | (num_nodes, hours) | MW | Transmission losses, per node: half of each line's loss at each of its two end buses (as the bus balances take it), summed over the node's buses, lines inside a node included. Its sum over nodes is the system's loss in each step. Written when the dispatch has a loss model (any `loss_model` but `none`) and in the ACOPF modes; attribute `dimensions = "nodes x hours"` |

Losses are kept per node rather than per line: the file has no stable identity for the operational lines (buses, parallel lines, transformers), and a node-pair array like `power_flow` would add another `(num_nodes, num_nodes, hours)` array to every year. Files written before this version have no `line_losses` and no `transmission_losses`; the energy-flow Sankey then estimates the losses from the nodes' `losses` factors or the flows, as before.

With a rolling horizon, each window contributes only its committed steps (the overlap tail is dropped), as for every other time series.

### EV Data

| Dataset | Shape | Units | Description |
|---------|-------|-------|-------------|
| `EV_charging` | (num_nodes, hours) | MW | EV charging demand |
| `EV_V2G` | (num_nodes, hours) | MW | Vehicle-to-grid power |
| `EV_soc` | (num_nodes, hours) | MWh | EV fleet SOC |
| `EV_loss` | (num_nodes, hours) | MW | Unmet EV demand |

### Other

#### loss_of_inertia

| Property | Value |
|----------|-------|
| Shape | (hours,) |
| Type | float64 |
| Units | GW*s |
| Description | System inertia deficit |

#### technology_selling_prices/{generator_name}

Revenue analysis, one group per generator (despite the group name, not per technology), named like the generator's `generation/` dataset (see [Dataset Naming](#dataset-naming)). Generators that never produce are skipped.

**Attributes:**

| Attribute | Type | Description |
|-----------|------|-------------|
| `total_generation` | float | Energy sold over nodes and hours (MWh) |
| `total_revenue` | float | Sum of price × energy ($) |
| `average_selling_price` | float | `total_revenue / total_generation` ($/MWh) |
| `technology_type` | string | Generator type |
| `units` | string | Units of the first three. Files without it have `total_generation` and `total_revenue` as sums over the steps: multiply them by `temporal_resolution_hours` |

**Dataset: `prices_weights`**

| Property | Value |
|----------|-------|
| Shape | (n_entries, 3) |
| Type | float64 |
| Columns | [price ($/MWh), generation (MW), timestep] |
| Description | One row per node and hour with output above zero |

#### primary_energy/

Written when the primary energy model is active.

| Content | Kind | Description |
|---------|------|-------------|
| `total_fuel_supply/{fuel}` | dataset | Fuel supplied per period of `primary_energy_resolution` hours from the start of the year |
| `total_ne_demand_satisfied/{fuel}` | dataset | Non-electric demand served (same periods) |
| `total_loss_of_supply/{fuel}` | dataset | Unserved fuel demand (same periods) |
| `total_arrival_overflow/{fuel}` | dataset | Fuel shipped in an earlier window that found no room in the tank when it arrived (same periods). Only for the fuels that had a shipment in transit between windows; absent otherwise |
| `final_storage_levels/{fuel}` | dataset | Storage levels at the end of the year |
| `transport_flows/{fuel}` | dataset | Flows per route and period `[routes x periods]` |
| `fuel_for_power/{unit}` | dataset | Fuel burnt by each fuel-coupled unit `[nodes x steps]`, in fuel units per step (attribute `units`); `{unit}` is the unit's dataset name in the per-generator groups |
| `total_fuel_cost`, `total_transport_cost`, `total_loss_penalty` | attributes | Cost totals ($) |

Rolling-horizon windows contribute only their committed steps (the overlap with the next window is dropped, as for the dispatch arrays). The periods count from the start of the year. A period's supply and flows are what was bought and shipped in the committed steps of the windows that cover it, and the cost totals add up those.

#### n1_security/

Written when N-1 security results exist.

| Content | Kind | Description |
|---------|------|-------------|
| `security_cost` | attribute | Cost of N-1 security ($); 0 unless `compute_security_cost` is on (see `n1_security_cost` above) |
| `gen_reserve_duals` | dataset (hours,) | Dual of the generation N-1 reserve constraint (USD/MW) |
| `trans_reserve_duals/line_{l}_outage_{k}_dir_{d}` | datasets | Duals of the transmission contingency constraints (USD/MW). `l` and `k` count from 1 the lines of the configuration, without those with both ends on one bus, and then the transformers; `d` is 1 or -1, the direction of the overload from the lower-numbered bus to the higher or back |
| `binding_contingencies` | dataset (bytes) | IDs of binding contingencies |

#### ac_power_flow/

Written in unit-commitment dispatch with the [AC power flow verification](../formulation/dc-power-flow.md#ac-power-flow-verification) on (`power_flow_mode: dcopf_ac_verify` or `ac_power_flow.enabled: true`) and more than one bus. The time axis is the year's, and a step that was not checked (`check_hours`), or whose window failed, is NaN in every series. A step whose power flow did not converge has `converged` 0 and NaN in the other series but `max_mismatch`.

| Content | Kind | Units | Description |
|---------|------|-------|-------------|
| `converged` | dataset (hours,) | | 1 when the power flow converged, 0 when it did not |
| `max_mismatch` | dataset (hours,) | p.u. | Largest bus power mismatch at the last iteration |
| `losses` | dataset (hours,) | MW | Active power losses of the network |
| `voltage_violations` | dataset (hours,) | | Buses with a voltage outside `voltage_min_pu`-`voltage_max_pu` |
| `branch_overloads` | dataset (hours,) | | Branches above their rating. DC lines, which carry what the dispatch set, and branches with a rating of 0 are not checked |
| `voltage_magnitude` | dataset (buses, hours) | p.u. | Voltage magnitude |
| `voltage_angle` | dataset (buses, hours) | radians | Voltage angle |
| `branch_flow` | dataset (branches, hours) | MVA | Apparent power of each branch, the larger of its two ends |
| `bus_id` | dataset (buses,), string | | Name of each bus of the bus axis |
| `branch_id` | dataset (branches,), string | | Name of each branch of the branch axis (lines, then transformers); `{bus}-{bus}` for a line that comes from `nodes_connections` |
| `branch_type` | dataset (branches,), string | | `line`, `dc_line` or `transformer` |
| `branch_from_bus`, `branch_to_bus` | datasets (branches,) | | The branch's end buses, 0-based positions in `bus_id` |
| `branch_rating` | dataset (branches,) | MVA | `rated_power_mva` of a transformer, `capacity_mw` of a line (MW taken as MVA); 0: no limit |
| `steps_checked`, `steps_converged` | attributes | | Steps with a power flow, and those that converged |
| `steps_with_voltage_violations`, `steps_with_overloads` | attributes | | Converged steps with at least one |
| `lowest_voltage`, `highest_voltage` | attributes | p.u. | Extremes over buses and steps; absent when no step converged |
| `highest_loading` | attribute | | Highest `branch_flow` / `branch_rating` of the checked branches; absent without one |
| `voltage_min_pu`, `voltage_max_pu` | attributes | p.u. | The limits the voltages were checked against |

The buses and branches are those of the network the dispatch solved: with `network_reduction`, the reduced one.

---

## global/ and inter_system/

`global/` holds meta-network totals and is written for every run:

| Content | Description |
|---------|-------------|
| `global/summary_results/{year, total_cost, renewable_penetration, co2_emissions, loss_of_load, total_generation, total_demand, transmission_losses}` | Expandable datasets, one row per year |
| `global/cost_breakdown/year_YYYY/` | Same attributes as `/cost_breakdown/year_YYYY/` |
| `global/demand/year_YYYY_base_demand` | Same array as `/demand/year_YYYY_base_demand`, `(hours, num_nodes)` float32 |

`inter_system/detailed_results/year_YYYY_threshold_0/power_flow/{A}_to_{B}` holds the hourly flow (MW) on the lines from system A to system B (each line's bus ends are mapped to their nodes, then to their systems). It is written only for runs with more than one system.

Per-system copies of `detailed_results/` and `summary_results/` are not written; readers slice the global node axis with the `subsystem_*` root attributes.

---

## Virtual Generator and Battery Datasets

Virtual generators and batteries from technology investments appear in the HDF5 output **after** the original physical units.

### Ordering Convention

Dataset ordering within each group follows the adapter ordering:

1. **Original generators** (from `sys.generators` in config) --- e.g., "Diesel_1", "Solar_PV", "Wind"
2. **Virtual generators** (from technology investments) --- e.g., "Investment Solar PV", "Investment Wind"
3. **Original batteries** (from `sys.batteries` in config) --- e.g., "Li_Ion_1"
4. **Virtual batteries** (from battery technology investments) --- e.g., "Investment Battery"

Virtual units use the same dataset structure as their physical counterparts.

### Identifying Virtual Units

Virtual unit names start with `"Investment "`, followed by the technology's dataset name (`Investment Island - Solar PV` for technology `Island/Solar PV`). They do not appear in `system_configuration/generators/` or `batteries/`, which only list the configured units; the candidate technologies are in `system_configuration/technologies/` and `battery_technologies/`. The results dashboard, the results charts and the financial analysis cost a virtual unit with its technology's operating costs, and charge its fixed O&M, like every unit's, on the `rated_power` attribute of its `generation/` (or `battery_discharge/`) dataset.

---

## Dataset Dimensions and Data Types

| Category | Dataset Pattern | Shape | dtype | Units |
|----------|----------------|-------|-------|-------|
| Generation | `generation/{name}` | (N, H) | float64 | MW |
| Status | `gen_status/{name}` | (N, H) | float64 | units online |
| Startup | `gen_startup/{name}` | (N, H) | float64 | units started |
| Curtailment | `curtailment` | (N, H) | float64 | MW |
| Bat. charge | `battery_charge/{name}` | (N, H) | float64 | MW |
| Bat. discharge | `battery_discharge/{name}` | (N, H) | float64 | MW |
| Bat. SOC | `battery_soc/{name}` | (N, H) | float64 | MWh |
| Bat. spillage | `battery_spillage/{name}` | (N, H) | float64 | MW |
| Reservoir level | `reservoir_level/{name}` | (N, H) | float64 | MWh-eq |
| Reservoir spill | `reservoir_spillage/{name}` | (N, H) | float64 | MW-eq |
| Reservoir pump | `reservoir_pump/{name}` | (N, H) | float64 | MW |
| Electrolyzer power | `electrolyzer_power/{name}` | (N, H) | float64 | MW |
| Electrolyzer H2 | `electrolyzer_h2/{name}` | (N, H) | float64 | kg/h |
| Capacity factor | `capacity_factor/{name}` | (N, H) | float64 | 0-1 |
| Operating cost | `operating_cost/{name}` | (N, H) | float64 | $/MWh |
| LCOE | `lcoe/{name}`, `battery_lcoe/{name}` | (N,) | float64 | $/MWh |
| Demand (detailed) | `demand` | (N, H); (H, N) in older files when N ≥ H | float32 | MW |
| Demand (per year) | `/demand/year_YYYY_base_demand` | (H, N) | float32 | MW |
| Rooftop solar | `rooftop_generation` | (H, N) | float64 | MW |
| Power flow | `power_flow` | (N, N, H) | float64 | MW |
| Prices | `electricity_prices` | (H,) | float64 | $/MWh |
| Nodal prices | `nodal_electricity_prices` | (N, H) | float64 | $/MWh |
| Loss of load | `loss_load` | (N, H) | float64 | MW |
| Line losses | `line_losses` | (N, H) | float64 | MW |

Where **N** = `num_nodes` and **H** = time steps in the year (8760 at hourly resolution, 8760 / `temporal_resolution_hours` otherwise; the unit-commitment horizon in UC mode).

---

## Derived Metrics Formulas

Computed by `Orchestrator._compute_derived_metrics()` after each year's dispatch. The capacity factor and the operating cost are hourly, the LCOE is one figure per unit and node for the year. Index g = generator, b = battery, n = node, t = time step.

### Capacity Factor

\[CF_{g,n,t} = \frac{P_{g,n,t}}{P^{rated}_{g,n}}\]

\(P^{rated}\) is the MW of the unit in service at the node that year, also for what the master built (the `rated_power` attribute of the unit's `generation/` dataset). For batteries, the rated discharge power replaces \(P^{rated}\) and discharge replaces output.

### Operating cost

\[OC_{g,n,t} = \frac{(c^{fuel}_{g,n} + \tilde{c}^{fixed}_{g,n} + c^{maint}_{g,n}) \, P_{g,n,t} + c^{start}_{g,n} \, SU_{g,n,t}}{P_{g,n,t}}, \qquad \tilde{c}^{fixed}_{g,n} = \frac{c^{fixed}_{g,n} \, \bar{P}_{g,n} \, T / 8760}{\sum_t P_{g,n,t}}\]

for hours with output, and 0 otherwise. \(c^{fuel}\), \(c^{fixed}\) ($/MW·yr), \(c^{maint}\) and \(c^{start}\) are the generator's `fuel_cost`, `fixed_cost`, `maintenance_cost` and `start_up_cost`, \(\bar{P}\) the MW its fixed O&M is charged on and \(T\) the hours dispatched; the fixed O&M of those hours is spread over the energy produced in them; \(SU\) is the startup variable (UC mode). When `fuel_cost` is 0, the fuel cost is taken from the fuel registry as price / energy content / efficiency.

### LCOE

One figure per unit and node: what the unit costs in the year over the energy it delivers.

\[LCOE_{g,n} = \frac{\sum_t OC_{g,n,t} \, P_{g,n,t} + \sum_t \lambda_{n,t} \, P^{pump}_{g,n,t} + A_{g,n} \, T / 8760}{\sum_t P_{g,n,t}}\]

\[LCOE_{b,n} = \frac{\sum_t \lambda_{n,t} \, P^{ch}_{b,n,t} + c^{maint}_{b,n} \sum_t (P^{ch}_{b,n,t} + P^{dis}_{b,n,t}) + (c^{fixed}_{b,n} \, \bar{P}_{b,n} + A_{b,n}) \, T / 8760}{\sum_t P^{dis}_{b,n,t}}\]

- \(A\) ($/yr) is the investment annuity of what the master built and is in service that year: MW (and MWh) × investment cost × the annuity factor the master itself charges, over the technology's `lifetime` at the run's `discount_rate`, with the interest of its construction time (`lead_time`).
- **The units of the configuration carry no investment**: their cost was spent before the run, and the results do not have it. Their LCOE is operation, maintenance and fuel. The life extension of existing units and the expansion of existing reservoirs are not in the LCOE either.
- The energy a battery buys to charge, and that a reservoir plant buys to pump, is paid at the nodal price \(\lambda\) of each hour. Its losses are in the energy bought, which is more than the energy delivered. Without prices the LCOE of a unit that bought energy is NaN.
- With hours of failed dispatch windows, \(T\) and the sums cover the hours dispatched.

It is the levelised cost of Calliope: annualised investment, scaled by the share of the year simulated, plus operation, over generation. The financial analysis (`compute_technology_financials`) computes the same figure per unit and year, summed over nodes, with the discount rate of its own assumptions (8 % by default).

There is no value-adjusted LCOE. Files written before 0.5 hold a `vallcoe/` and a `battery_vallcoe/` that applied fixed weights to the hourly operating cost.

---

## master/

Written by `development` runs, also with `master_only`, once the master problem is solved: its operation on the days it models (the representative and critical days, or the TSAM periods), each standing for `weight` days of its year. It is the master's own solution, what its costs, RE share and curtailment limit are computed from, not the hourly dispatch of `detailed_results/`. Not written under Benders (the master has no operation of its own: its days are subproblems solved apart) nor with MGA. In a myopic run each year's master gives its year, written with the year's checkpoint, so a resumed run keeps the years it restores.

### master/days/

One row per modelled day, in the order the days are laid out in the `year_YYYY/` datasets; all datasets have the same length.

| Dataset | Type | Description |
|---------|------|-------------|
| `year` | int | Year |
| `start_step` | int | The day's first step within its year, 0-based (steps of `temporal_resolution_hours`) |
| `steps` | int | The day's steps (24 at hourly resolution) |
| `weight` | float | Days of the year the day stands for; a year's weights sum to 365 |
| `kind` | str | `representative`, `critical` or `period` (TSAM) |
| `date` | str | Date and hour of its first step, `YYYY-MM-DD HH:MM`, in the data's own calendar: year `y` is the (`y` − first year)-th 8760-h block from `date_start`, 29 February skipped |
| `scenario` | str | Stochastic master only: the scenario |

Attribute of `master/`: `temporal_resolution_hours`, the master's step.

### master/year_YYYY/

The same groups and datasets as `detailed_results/year_YYYY_threshold_0/`, shape `(num_nodes, steps)`: the year's days one after another, in the order of `master/days/`. A value on several buses of a node is their sum. A year's energy is `Σ_steps value × weight of its day × temporal_resolution_hours`.

| Group or dataset | Units | Description |
|------------------|-------|-------------|
| `generation/{name}` | MW | Output of each existing generator and of each candidate technology the master can build (`Investment <technology>`, as in the dispatch) |
| `battery_charge/{name}`, `battery_discharge/{name}` | MW | Charge and discharge of each existing battery and battery technology |
| `battery_soc/{name}` | MWh | State of charge at the start of each step |
| `reservoir_level/{name}` | MWh-eq | Reservoir level at the start of each step |
| `reservoir_spillage/{name}`, `reservoir_pump/{name}` | MW-eq, MW | Spillage and pump-back, where the reservoir has them |
| `curtailment` | MW | Curtailment of the existing variable renewables and of the candidate ones (capacity in service × availability less output, as the annual curtailment limit counts it) |
| `loss_load` | MW | Load shedding |
| `demand` | MW | The demand the master served |

A unit that has no variable in a year (retired, or a candidate with no site) has no dataset in it. A stochastic master writes `master/scenario_<name>/year_YYYY/` (attribute `probability`) instead of `master/year_YYYY/`. The same arrays are in `Orchestrator.master_solution["operation"]` after `run(master_only=True)` (`esfex.io.master_operation`).

## npv_retirements/

Written when the system setting `npv_retirement` is on (empty datasets when no unit was retired): the existing units the NPV-based retirement took out of service for the whole horizon ([Capacity Expansion §9](../formulation/capacity-expansion.md#9-npv-based-iterative-retirement)). One entry per retired unit location; all datasets have the same length.

| Dataset | Type | Description |
|---------|------|-------------|
| `kind` | str | `generator` or `battery` |
| `key` | str | Unit key in the configuration |
| `name` | str | Unit name |
| `index` | int | 0-based index in `system_configuration/generators/` (or `batteries/`), as in `retirement_gen_{g}` |
| `node` | int | 0-based node |
| `year` | int | First year the unit is out of service (the first planning year; in a myopic run, the year whose master retired it) |
| `npv` | float | The unit's NPV when it was retired ($) |
| `iteration` | int | Round of the NPV iteration that retired it |
| `capacity_mw` | float | The unit's configured MW at that node (`rated_power`, or `MaxDischargePower` for a battery) |
| `share` | float | That MW's share of the unit's configured MW over all nodes |

Attributes: `threshold` (`npv_retirement_threshold`, $) and `max_iterations`. The retired generators also count in the `retirement_gen_{g}` attributes of `detailed_results` from `year` on (their nodes fully retired), which the dashboard's retirement chart reads. Batteries have no retirement attribute; this group is where their retirements are listed. The retired units' capacity in the dispatch, and the `rated_power` (MW in service) of their `generation/` and `battery_discharge/` datasets, is 0 from `year` on.

## diagnostics/

Written at the end of the run, also when it fails. Files written before ESFEX 0.4 have no `diagnostics/` group; readers (`esfex summary`, `esfex.api`) treat a missing group as "not recorded".

### diagnostics/warnings

The WARNING and ERROR records the run logged (ESFEX's own and the Julia models' `@warn` lines; with `esfex run`, those of the configuration load too), grouped by kind: the logger plus the first line of the message with quoted names replaced by `'*'` and numbers by `#`.

| Content | Kind | Description |
|---------|------|-------------|
| `records` | compound dataset, one row per kind | Fields `time` (ISO 8601, first record of the kind), `level` (the highest: `WARNING`, `ERROR`, `CRITICAL`), `logger`, `category` (the kind), `message` (the first record's full message), `count` (int64); most frequent first. Strings are variable-length UTF-8 |
| `count_by_category` | attribute (JSON string) | `{category: count}` |
| `total` | attribute (int) | Number of records |
| `kinds` | attribute (int) | Number of kinds |

Readers also accept `records` written as a string dataset with one JSON object per row.

```python
import json, h5py

with h5py.File("island_15012026_1030.h5", "r") as f:
    if "diagnostics/warnings" in f:
        for row in f["diagnostics/warnings/records"][()]:
            print(row["count"], row["level"].decode(), row["message"].decode())
```

Text that Julia or a solver prints directly (the solver log) is not a log record and is not collected.

### diagnostics/master

Written after the master problem (development mode, monolithic solver, not with MGA/SPORES or Benders): which constraint families bind in each master solve, what they cost at the margin and which slack or penalty variables the plan pays for. A myopic run has one group per year (`year_YYYY`, each from that year's master); a perfect-foresight run splits its single solve by the year in the rows' names (`..._y{y}`, every row of a representative day included), and puts the rows without one (the build limits over the whole horizon) in `all`. Files written before this group existed, and runs that do not write it, simply lack it: readers must tolerate its absence. See [Why did the master build this?](../user-guide/master-problem.md#why-did-the-master-build-this-binding-constraints-and-duals) for how to read it.

Attributes of `diagnostics/master`: `schema` (`esfex.master_diagnostics/1`), `planning_mode`, `description`. Attributes of each year group: `year` (absent on `all`), `duals_available` (false when the solver returned no duals, e.g. a MIP: the binding counts then come from the tight rows alone and the dual columns are NaN) and `status` (the solver's termination status).

Each group holds three compound datasets (one row per record; strings are UTF-8):

**`binding`**: one row per constraint family (all families of the model, binding or not):

| Field | Type | Description |
|-------|------|-------------|
| `family` | str | Family id (`re_target`, `budget`, `curtailment_cap`, `adequacy`, `co2_budget`, `tech_build_limit`, `tech_capacity`, `power_balance`, `line_capacity`, `user:<name>`, …; see the [Constraint Catalog](constraint-catalog.md#families-in-the-binding-report)) |
| `label` | str | Readable name ("RE target", "Annual budget (investment)", …) |
| `code` | str | The [Constraint Catalog](constraint-catalog.md) family code (`RE-2`, `BUD-1`, …; empty when none) |
| `kind` | str | `policy`, `build_limit`, `operation`, `structural` (definitions and dynamics, always tight) or `other` |
| `units` | str | Unit of the duals (`$/MWh`, `$/MW`, `$/$`, `$/t`, `$/unit`) |
| `count_binding` | int | Rows that bind: an inequality at its bound (within 1e-6 relative) or any priced row; an equality only by its dual |
| `count_priced` | int | Rows with a dual (|dual| > 1e-9 $ per unit) that is, for an inequality, at least the row's slack: an interior-point solution leaves a small dual on rows that are slack |
| `count_total` | int | Rows of the family in the group |
| `max_abs_dual` | float | Largest |dual| of the priced rows ($ per unit) |
| `sum_abs_dual` | float | Sum of the |duals| of the priced rows |

**`top`**: the rows with the largest |dual| outside the structural families (at most 20 per group, 5 per family, each name once): `name` (the row's name), `family`, `label`, `dual` (signed), `units`.

**`slacks`**: the slack and penalty variables the plan pays for (a value above 1e-6 and above the variable's reduced cost, at a cost above 1e-8 of the objective), largest cost first:

| Field | Type | Description |
|-------|------|-------------|
| `name` | str | Variable name (`slack_re_s1_y1`, `curtailment_excess_s1_y1`, `slack_budget_y1`, `slack_cap_y1_node2`, `co2_budget_violation_y1_<group>`), or for the representative days' variables a pattern `op_y{y}_d*_<kind>` (`load_shed`, `reserve_static_shortfall`, `reserve_dynamic_shortfall`, `inertia_shortfall`, `load_shed_sector_<sector>`; `sc{k}_` in front per stochastic scenario) |
| `family` | str | The family whose penalty it is (`re_target`, `budget`, …, `load_shed`) |
| `label` | str | Readable name ("RE target shortfall", "Budget overrun", …) |
| `value` | float | Amount, in `value_units`: `$` (budget overrun), `MW` (adequacy shortfall), `MWh/yr` (RE shortfall, growth-cap excess, curtailment above the cap, the representative days' shed and shortfalls scaled to the year), `t` (CO2 above the budget) |
| `value_units` | str | Unit of `value` |
| `unit_cost` | float | Price per unit of `value` as the objective charges it ($) |
| `cost` | float | `value × unit_cost` ($) |
| `count` | int | Variables summed (1 for an annual slack; the steps with a value for a representative-day kind) |

**Sign and units of the duals.** A dual is the cost of tightening the row by one unit of its right-hand side (for an equality row, of raising it): `−shadow_price` in JuMP's convention, ≥ 0 for a binding inequality of the minimised cost. Money is in $. A row tagged with a year is in that year's own money: the objective's discount factor `(1 + discount_rate)^-(y-1)` is taken off, so the RE target's dual compares directly with `FRE_penetration_loss` (an unattainable target binds at exactly that penalty). In the `all` group the rows of different years keep the discounting of the objective. A row with its own slack (RE target and growth cap, curtailment cap, budget, adequacy, CO2 budget) is measured per unit of that slack: the curtailment cap per MWh/yr of curtailment, although its row is scaled down by the largest day weight. The hourly rows of the representative days carry the days' weight (the days of the year each stands for), so their duals are per MW over the year. A stochastic master's scenario rows carry the scenario's probability.

```python
from esfex.io.master_diagnostics import read_master_diagnostics

groups = read_master_diagnostics("results.h5")   # {} when absent
for name, g in groups.items():
    for r in g["binding"]:
        if r["count_priced"] and r["kind"] == "policy":
            print(name, r["label"], r["max_abs_dual"], r["units"])
    for s in g["slacks"]:
        print(name, s["label"], s["value"], s["value_units"], s["cost"])
```

## Checkpoint of a Myopic Run

Not part of the HDF5 file: a myopic `development` run keeps its checkpoint in a JSON file beside it, `<results stem>.checkpoint.json` (named in the root attribute `checkpoint`), for [`esfex run --resume`](../user-guide/cli.md#resuming-an-interrupted-run). It is a sidecar rather than a group so that it can be replaced in one step after every year (written aside, then renamed; HDF5 can neither replace a group atomically nor give back a deleted group's space) and so that it can be read without h5py. Schema `esfex.checkpoint/1`:

| Field | Meaning |
|-------|---------|
| `status` | `running` or `complete` |
| `phase` | Where the run is: `master` (planning the years one by one), `dispatch` (every year planned, dispatching them) or `complete` |
| `resume_at` | `{"phase", "year"}`: the first year a resume solves (`null`: none left) |
| `last_completed_year` | Last dispatched year, `null` before the dispatch |
| `master.completed_years` | Master years solved |
| `dispatch.completed` | Dispatched years: `year`, `feasible` (every window solved), `objective` ($) |
| `run` | `years`, `start_year`, `dispatch_years` (`null`: all) of the run; a resume keeps them |
| `case` | `esfex_version`, `config_hash` (SHA-256 of the configuration but `logging` and the solver's `verbose`, `threads`, `time_limit`), `data_files` (`size` and `sha256` of each input file the configuration names) |
| `warnings` | The run's warnings so far, as [`/diagnostics/warnings`](#diagnosticswarnings) holds them |
| `resumes` | One entry per resume: `time`, `from_year`, `phase`, `forced` (the differences `--force-resume` let through) |
| `state` | What the next year starts from: in phase `master` the myopic loop's state (builds per technology and build year, retirements, capacity in service per year, NPV retirements, fuel capacity, RE shares, annuities, yearly costs, master diagnostics, the representative days), in phase `dispatch` the master plan of every year and the carry-over of the last dispatched year (fuel tank levels, fuel in transit); `null` once complete |

Arrays, tuples, sets and dictionaries with keys that are not strings are tagged in `state` (`{"__nd__": dtype, "shape", "data"}`, `{"__tuple__": [...]}`, `{"__set__": [...]}`, `{"__dict__": [[key, value], ...]}`, non-finite numbers `{"__float__": "inf"}`) so that `esfex.io.checkpoint.read_checkpoint` gives them back exactly; the file is strict JSON. When a resume starts, it deletes from the results file the `year_YYYY…` members of `detailed_results/`, `cost_breakdown/`, `demand/`, `global/` and `inter_system/` and the `summary_results` rows of the years the checkpoint does not list as dispatched, and sets `export_complete` to `False` until the run ends.

## MGA/SPORES Results

When near-optimal alternative generation is enabled (`master_problem.mga.enabled: true`), an `/mga/` group is added to the main results file (there is no separate MGA file). The same layout serves both methods; the `method` and `objective` attrs tell which generator produced each alternative.

```
<results>.h5
└── mga/
    ├── @method = "mga" | "spores"
    ├── @objectives = [...]            # Distinct objectives in display order
    ├── @num_alternatives              # Found, with the cost-optimal plan
    ├── @requested_alternatives        # Asked for, without the cost-optimal plan
    ├── @failures = [...]              # One line per alternative the solver did not solve
    ├── @slack_fraction
    ├── @optimal_cost
    ├── @export_timestamp
    ├── @years
    ├── generator_names                 # bytes; index of cumulative_gen_capacity axis 1
    ├── battery_names                   # bytes
    ├── alternative_0/                  # Cost-optimal seed
    │   ├── @is_optimal = True
    │   ├── @objective = "cost_optimal"
    │   ├── @gini_nodes, @gini_technologies  # equity of the plan's builds
    │   ├── tech_investment             # (years, technologies, nodes)
    │   ├── bat_tech_power_investment   # (years, battery_technologies, nodes)
    │   ├── bat_tech_capacity_investment # (years, battery_technologies, nodes)
    │   ├── transfer_investment         # (n, 4) records, only if non-empty
    │   ├── cumulative_gen_capacity     # (years, generators, nodes)
    │   └── re_penetration              # (years,)
    ├── alternative_1/
    │   ├── @objective = "hsj_diversity"          # under method=mga
    │   │   or                "capacity_scores"   # under method=spores
    │   └── ... (same datasets as alternative_0)
    ├── alternative_K/
    └── systems/{name}/                 # Multi-system runs only
        ├── @node_offset, @node_count   # the system's own nodes
        ├── @nodes                      # node of each column of its slices:
        │                               # its own and its development zones'
        ├── generator_names, battery_names
        └── alternative_N/              # @cost, @gini_nodes, @gini_technologies;
                                        # system slices of the datasets
```

### mga/ (root attributes)

| Attribute | Type | Description |
|-----------|------|-------------|
| `method` | string | `"mga"` or `"spores"`. Older result files without it are read as `"mga"` |
| `objectives` | string[] | Distinct objectives of the non-optimal alternatives, in display order |
| `num_alternatives` | int | Alternatives found (including cost-optimal) |
| `requested_alternatives` | int | Alternatives asked for, without the cost-optimal plan: `num_alternatives` of the config for MGA; under SPORES, `num_alternatives` for `capacity_scores` plus one for each other objective |
| `failures` | string[] | One line per alternative not solved, with the status of its solve; `"capacity_scores: not attempted after SPORE n"` for each alternative of the SPORES scores' loop after an unsolved one |
| `slack_fraction` | float | Cost slack used (e.g., 0.05 = 5%) |
| `optimal_cost` | float | Cost-optimal objective value ($) |
| `export_timestamp` | string | ISO timestamp when the `/mga/` group was written |
| `years` | int[] | Planning-horizon years (same as the rest of the file) |
| `num_systems` | int | Number of systems (multi-system runs only) |

### mga/alternative_N/ (Attributes)

| Attribute | Type | Description |
|-----------|------|-------------|
| `alternative_id` | int | 0 = cost-optimal, 1..K = non-optimal alternatives |
| `is_optimal` | bool | True for the cost-optimal seed |
| `cost` | float | Actual system cost ($) |
| `diversity_objective` | float | Objective value at this alternative. For `method=mga` this is the HSJ objective (MGA-4) at the alternative's own plan: its builds in MW, each times its weight; for `method=spores` it is the value of the SPORES objective named by `attrs["objective"]`. Absent for `alternative_0` |
| `objective` | string | Which objective produced this alternative: `"cost_optimal"` (seed), `"hsj_diversity"` (any MGA alt), or one of `"capacity_scores"`, `"min_total_build"`, `"hsj_diversity"` (SPORES alts). Older files without it are read as `"cost_optimal"` for the seed and `"hsj_diversity"` for the rest |
| `gini_nodes` | float | Gini coefficient of the plan's builds (MW of candidate technologies and battery technology power, summed over the horizon) among the nodes, each weighted by its demand over the horizon (base and EV; equal weights when the run holds no demand per node). 0 = every node builds in proportion to its demand; 1 = all builds at a node without demand. NaN when the plan builds nothing. See [Capacity Expansion § 15.12](../formulation/capacity-expansion.md#1512-equity-of-the-alternatives) |
| `gini_technologies` | float | Gini coefficient of the same builds among the candidate technologies and battery technologies, with equal weights. NaN when the plan builds nothing. Each `systems/{name}/alternative_N/` of a multi-system run carries both coefficients over that system's nodes and technologies |

### mga/alternative_N/ (Datasets)

| Dataset | Shape | Type | Units | Description |
|---------|-------|------|-------|-------------|
| `tech_investment` | (years, technologies, nodes) | float64 | MW | New capacity per technology (order of `system_configuration/technologies/`) |
| `bat_tech_power_investment` | (years, battery_technologies, nodes) | float64 | MW | New battery power per battery technology |
| `bat_tech_capacity_investment` | (years, battery_technologies, nodes) | float64 | MWh | New battery energy per battery technology |
| `transfer_investment` | (n, 4) | float64 | MW | One row `[year, i, j, value]` per pair of nodes `i < j` that gains capacity in the year; absent when there are none |
| `cumulative_gen_capacity` | (years, generators, nodes) | float64 | MW | Cumulative capacity per generator (with degradation/retirement) |
| `re_penetration` | (years,) | float64 | fraction | RE penetration ratio per year |

The technology axes have length 1 (all zeros) when the system has no technologies of that kind. The node axis and `i`, `j` are nodes: the values of a node's buses are summed (transmission between two buses of one node is left out).

---

## Reading HDF5 Results

### Basic Example with h5py

```python
import h5py
import numpy as np

with h5py.File("island_15012026_1030.h5", "r") as f:
    # --- Metadata ---
    num_years = f.attrs["num_years"]
    num_nodes = f.attrs["num_nodes"]
    print(f"Simulation: {num_years} years, {num_nodes} nodes")

    # --- Summary across all years ---
    years = f["summary_results/year"][:]
    costs = f["summary_results/total_cost"][:]
    re_pen = f["summary_results/renewable_penetration"][:]

    for y, c, r in zip(years, costs, re_pen):
        print(f"  Year {y}: cost=${c:,.0f}, RE={r:.1%}")

    # --- Detailed: generation for a specific year ---
    gen_grp = f["detailed_results/year_2030_threshold_0/generation"]
    for name in gen_grp:
        gen_output = gen_grp[name][:]          # (num_nodes, hours)
        print(f"{name}: {gen_output.sum():.0f} MW·step, fuel={gen_grp[name].attrs['fuel']}")
```

### Reading Investment Decisions

```python
import h5py

with h5py.File("island_15012026_1030.h5", "r") as f:
    year_grp = f["detailed_results/year_2030_threshold_0"]
    techs = f["system_configuration/technologies"]

    # Scalar attributes: investment_tech_investment_power_{t}_{n}, ...
    for attr_name, value in year_grp.attrs.items():
        if attr_name.startswith("investment_tech_investment_power_"):
            t, n = map(int, attr_name.rsplit("_", 2)[-2:])
            tech_name = techs[f"technology_{t}"].attrs["name"]
            print(f"  {tech_name} at node {n}: {value:.1f} MW")
```

### Reading Battery SOC Profiles

```python
import h5py
import matplotlib.pyplot as plt

with h5py.File("island_15012026_1030.h5", "r") as f:
    soc_grp = f["detailed_results/year_2030_threshold_0/battery_soc"]
    name = next(iter(soc_grp))
    soc = soc_grp[name][:]                   # (num_nodes, hours)

    # Plot SOC for node 0 over the first week
    hours = range(168)
    plt.figure(figsize=(12, 4))
    plt.plot(hours, soc[0, :168])
    plt.xlabel("Hour")
    plt.ylabel("SOC (MWh)")
    plt.title(f"{name} state of charge - Node 0, Week 1")
    plt.grid(True)
    plt.show()
```

### Reading Demand

```python
import h5py

with h5py.File("island_15012026_1030.h5", "r") as f:
    hours = f["detailed_results/year_2030_threshold_0/electricity_prices"].shape[0]
    demand = f["detailed_results/year_2030_threshold_0/demand"][:]
    if demand.shape[0] == hours and demand.shape[1] != hours:
        demand = demand.T                    # -> (num_nodes, hours)

    base = f["demand/year_2030_base_demand"][:]   # always (hours, num_nodes)
```

### Reading Electricity Prices

```python
import h5py
import numpy as np

with h5py.File("island_15012026_1030.h5", "r") as f:
    year_grp = f["detailed_results/year_2030_threshold_0"]

    # System-average prices
    prices = year_grp["electricity_prices"][:]
    print(f"Average price: ${np.mean(prices):.2f}/MWh")
    print(f"Peak price: ${np.max(prices):.2f}/MWh")

    # Nodal prices (locational marginal prices)
    nodal = year_grp["nodal_electricity_prices"][:]
    print(f"Nodal prices shape: {nodal.shape}")  # (num_nodes, hours)

    # Price spread between nodes
    price_spread = nodal.max(axis=0) - nodal.min(axis=0)
    print(f"Average nodal spread: ${np.mean(price_spread):.2f}/MWh")
```

### Reading MGA Results

```python
import h5py

with h5py.File("island_15012026_1030.h5", "r") as f:
    if "mga" in f:
        mga = f["mga"]
        n_alts = mga.attrs["num_alternatives"]
        optimal_cost = mga.attrs["optimal_cost"]
        slack = mga.attrs["slack_fraction"]

        print(f"MGA: {n_alts} alternatives, {slack:.0%} slack")
        print(f"Optimal cost: ${optimal_cost:,.0f}")

        alt_keys = sorted((k for k in mga if k.startswith("alternative_")),
                          key=lambda s: int(s.rsplit("_", 1)[-1]))
        for k in alt_keys:
            alt = mga[k]
            cost = alt.attrs["cost"]
            tech_inv = alt["tech_investment"][:]        # (years, techs, nodes)
            bat_inv = alt["bat_tech_power_investment"][:]
            re_pen = alt["re_penetration"][:]

            print(f"\n{k}:")
            print(f"  Cost: ${cost:,.0f} ({(cost/optimal_cost - 1)*100:+.1f}%)")
            print(f"  Total technology investment: {tech_inv.sum():.0f} MW")
            print(f"  Total battery investment: {bat_inv.sum():.0f} MW")
            print(f"  Final RE penetration: {re_pen[-1]:.1%}")
```

### Reading Virtual Generator Output

```python
import h5py

with h5py.File("island_15012026_1030.h5", "r") as f:
    gen_grp = f["detailed_results/year_2035_threshold_0/generation"]

    # List all generators (original + virtual)
    all_gens = list(gen_grp.keys())
    print(f"All generators: {all_gens}")

    # Virtual generators have the "Investment " prefix
    for name in all_gens:
        data = gen_grp[name][:]
        total = data.sum()
        if name.startswith("Investment "):
            print(f"  [VIRTUAL] {name}: {total:,.0f} MW·step")
        else:
            print(f"  [ORIGINAL] {name}: {total:,.0f} MW·step")
```

Multiply sums by `temporal_resolution_hours` to get MWh.

### With the CLI

`esfex summary results/island_15012026_1030.h5` prints the per-year KPIs, the run's warnings and the master's binding constraints (`--json` for a JSON object; see [Using ESFEX from Scripts and Agents](../user-guide/scripts-and-agents.md)).

```bash
# Export to CSV (one folder per scenario under ./csv_results/)
esfex export -r island_15012026_1030.h5 -f csv -o ./csv_results/

# Export to Excel: writes ./export/island_15012026_1030.xlsx
esfex export -r island_15012026_1030.h5 -f excel -o ./export/
```

`-o` is always a directory. The export command has no year filter. See [Results Export § Export Commands](../user-guide/results-export.md#export-commands) for what each format contains and its limitations.
