# Configuration Guide

An ESFEX run is described by one YAML file. `esfex.config.loader.load_config()` reads it, converts each system, and validates the result against the Pydantic v2 models in `esfex.config.schema`. The CLI (`esfex run`, `esfex validate`) and the Studio both go through this loader. This page explains the file section by section; the [Configuration Reference](../reference/config-reference.md) lists every field.

The configuration drives a two-stage decomposition [**[25]**](../reference/bibliography.md#ref25): capacity expansion in the master problem [**[24]**](../reference/bibliography.md#ref24), then operational dispatch over a rolling horizon.

!!! warning "Unknown keys are ignored, with a warning"
    **Unknown keys are not errors.** A typo such as `min_up_time` (instead of `min_up`) or an obsolete key such as `demand_growth` has no effect. The loader logs a warning for each one with its full path (for example `Unknown configuration key systems.island.generators.diesel.min_up_time is ignored`), `esfex validate -c <file>` lists them, and so does the Studio's validation (category *Configuration*).

    Keys the loader translates are not reported: upper-case aliases (`TARGET_RE_PENETRATION`), flat `dc_*` / `DC_*` power-flow keys, penalty keys in any case, legacy `unit_*` / `bat_*` units, the Studio's `_gui_layout`, `_gui_styles`, `_technologies`, `_equipment_buses`, `visual_scaling`, `_geo_assets` and `_last_results`, and the free-form `plugins`, `solver.options` and `master_problem.solver_options`. Stochastic scenario multipliers report their own unknown keys.

---

## Top-Level Structure

| Key | Purpose | Required |
|---|---|---|
| `simulation_mode` | `development`, `economic_dispatch` or `unit_commitment` | no (default `development`) |
| `unit_commitment_hours` | Hours dispatched in `unit_commitment` mode | no (24) |
| `date_start` | Start timestamp `DD/MM/YYYY HH:MM` | no |
| `temporal` | Time step and rolling horizon | no |
| `solver` | Solver backend and options | no |
| `n1_security` | N-1 contingency constraints | no |
| `master_problem` | Capacity-expansion settings | no |
| `network_reduction` | Internal bus-network reduction | no |
| `enable_primary_energy` | Include the fuel supply chain (default `true`), in the dispatch and in the master problem, which then builds fuel storage, routes and electrolyzers and charges fuel-coupled units the fuel price. With `false`, a file that declares `primary_energy_sources` or `fuel_entry_points` loads with a warning that names the systems: no fuel availability, import, storage, transport or non-electric demand is modelled, and generators pay their own `fuel_cost` | no |
| `meta_network` | Systems to simulate and links between them | **yes** |
| `systems` | One configuration per system, inline or as a file path | **yes** |
| `risk` | Risk and resilience module | no |
| `logging` | `console_level: basic \| verbose \| debug` | no |
| `plugins` | Settings per plugin | no |

A minimal skeleton:

```yaml
simulation_mode: development
date_start: "01/01/2025 00:00"

meta_network:
  systems: [island]          # each name must exist under systems

systems:
  island: island_system.yaml # or an inline mapping, see Complete Example
```

### Simulation Modes

| Mode | Master problem | Dispatch | Horizon |
|---|---|---|---|
| `development` (default) | yes | LP (economic dispatch), or UC if `master_problem.use_uc_in_dispatch: true` | all simulated years |
| `economic_dispatch` | no | LP | all simulated years |
| `unit_commitment` | no | MIP with binary commitment, start-up costs and minimum up/down times | first `unit_commitment_hours` hours of the first year only |

In `development` mode the master problem decides investments and retirements for every year first; each year is then dispatched with those decisions fixed. The two dispatch-only modes use the existing fleet as configured.

`unit_commitment_hours` is not a window size: in `unit_commitment` mode the run is cut to one year and to the first `unit_commitment_hours` hours of it (at most 8,760).

`date_start` labels the hourly time index of the results, and its year is the first year label (`esfex run --start-year` overrides it). Demand is always read from the first row of the demand file. Every modelled year has 8,760 hours, leap years included: Feb 29 is skipped in the labels and dropped from leap-year data (see [Demand Data](demand-data.md#leap-years)).

---

## Temporal Configuration

```yaml
temporal:
  resolution_hours: 1             # operational time step (hours)
  use_rolling_horizon: true       # split each year into windows
  rolling_horizon_hours: 48       # window length
  overlap_hours: 24               # look-ahead appended to each window (< window)
  mid_term_resolution_hours: 24   # step of the year's mid-term run (reservoir levels, RE growth cap, operating budget)
  investment_resolution: 8760     # hours per investment period (8760 = yearly)
  primary_energy_resolution: 24   # fuel-model time step (hours)
  model_clock: America/Havana     # time base of every hourly series (default auto)
```

With the rolling horizon on, each year is solved as a sequence of windows. The overlap gives each window a look-ahead; only the non-overlapping part is kept, and storage state of charge, generator output and, with unit commitment, the units online (with what is left of their `min_up` and `min_down`) at the end of that part carry over to the next window. Stored energy has no value at the end of a window, so a window charges storage only for needs it can see: make the overlap long enough to reach the next demand peak (the default 24 h covers a daily cycle), or storage may be empty when a peak arrives just after a window boundary; ESFEX warns when the overlap is shorter than 24 h and the system has storage. The last window of each year must bring batteries back to at least their year-start SOC (soft, within `soc_end_tolerance`), so a year cannot spend its starting stored energy for free. Reservoirs do not depend on the look-ahead: before the windows of a year, the year is solved once on steps of `mid_term_resolution_hours` (a linear program, no unit commitment), and each window must end at or above the reservoir level of that schedule, so water is kept from the wet season for the dry one ([HYD-7](../formulation/reservoir-hydro.md#hyd-7-mid-term-schedule-rolling-horizon)). The default step of 24 h works on daily means and does not see a peak within the day, which the windows then cover with other units rather than fall below the schedule; with `mid_term_resolution_hours: 1` the run is hourly and schedules the water for that peak, at a longer solve. The overlap must be shorter than the window: an explicit `overlap_hours >= rolling_horizon_hours` is rejected, and the default shrinks to half the window when the window is 24 h or shorter. With `use_rolling_horizon: false` each year is one model.

`investment_resolution` groups years into investment periods: `8760` allows investment every year, `17520` every two years (years per period = `max(1, investment_resolution ÷ 8760)`).

There are no `battery_soc_resolution`, `ev_resolution` or `reserve_resolution` keys.

### Model clock

Every hourly series of a case (demand, availability) is on one clock, the model clock: the hour index `t` is the same instant at every node, in every system, also across inter-system links. Hour 0 is 1 January 00:00 on that clock. The clock is a fixed offset from UTC with no daylight saving time, so every model day has 24 hours.

| `temporal.model_clock` | Clock |
|---|---|
| `auto` (default) | The standard offset (no DST) of the time zone with the largest share of demand. Zones with the same standard offset count together; when demand is not known yet, every node counts once |
| an IANA zone, e.g. `America/Havana` | That zone's standard offset (UTC-5). A zone with daylight saving time is used at its standard offset all year |
| `UTC`, or a fixed zone such as `Etc/GMT+5` | That offset. In the `Etc` zones the sign is inverted: `Etc/GMT+5` is UTC-5 |

Each node's time zone comes from its coordinates (`node_coordinates`, or the node's position in the Studio). A node at sea (offshore, or just off the coastline) gets the zone of the nearest land within 200 km, daylight saving time included; only a node farther out, or outside every zone, gets the fixed offset of its 15° longitude band, with a warning.

The tools that write series put them on the clock and record it in `temporal.model_clock`:

- weather-derived availability (the [Grid Builder](../workflows/grid-auto-mapping.md#availability-profiles), the Solar PV and Wind workflows, the availability generator) comes in UTC and is shifted by the clock's offset (NASA POWER answers in local solar time, the offset of the 15° longitude band, and is shifted from that);
- the [Grid Builder demand forecast](../workflows/demand-distribution.md) is in each node's local civil time and is converted from the node's own zone, daylight saving time included.

The year wraps: clock hours that fall before 1 January or after 31 December of the source data read the other end of the same year. When a local clock springs forward, the skipped local hour is not used; when it falls back, the repeated local hour is used twice. Zones with a half-hour offset (UTC+05:30) are interpolated linearly between the two neighbouring hours.

`auto` is resolved once, the first time a tool writes a clock-dependent series, and from then on the case keeps that clock (a later demand forecast uses the clock the weather profiles already used). Files you prepare yourself must be on the same clock: set `temporal.model_clock` to it.

A run logs the clock (`Model clock: America/Havana standard time (UTC-05:00), …`) and, when the nodes lie in several zones, the zones found. A case that does not record its clock (`auto`, as every case written before this key existed) runs as before, with a warning that the time base of its series is unknown. ESFEX does not convert existing case files.

---

## Solver Configuration

```yaml
solver:
  name: highs        # highs, cbc, glpk, gurobi, cplex, scip, xpress, clarabel, scs, ipopt
  threads: 4
  time_limit: 10800  # seconds per solve, 0 = unlimited
  gap: 0.01          # relative MIP gap
  verbose: false
  options: {}        # solver-specific options
```

`master_problem.solver_options` (same format) is merged over `options` for the master solves only; the dispatch keeps `options` (see [Large LP Master Problems](solver-guide.md#large-lp-master-problems)). With HiGHS and no LP method set, the monolithic master runs interior point on the augmented system, without crossover, and the dispatch the dual simplex. With Gurobi and no method set, the monolithic master runs barrier without crossover, and the dispatch Gurobi's own choice.

`options` is passed to the JuMP optimizer. For HiGHS, the key `solver_method` selects the LP algorithm (`choose`, `simplex`, `ipm`, `ipx`, `hipo`, `pdlp`). Options that apply to one algorithm only are passed under `choose` and under that algorithm, and dropped with a warning under another one. For example, `simplex_scale_strategy` is dropped with `solver_method: ipm`, and `run_crossover` with `simplex`. `primal_feasibility_tolerance` and `dual_feasibility_tolerance` apply to every method:

```yaml
solver:
  name: highs
  threads: 4
  options:
    presolve: "on"
    solver_method: ipm
    run_crossover: "on"
    ipm_optimality_tolerance: 1.0e-8
```

The conic (`clarabel`, `scs`) and NLP (`ipopt`) solvers serve the AC-OPF modes of `power_flow_mode` that need them: `acopf_soc`, `acopf_qc` and `acopf_sdp` need a conic solver (HiGHS has no second-order cones), `acopf_polar` and `acopf_rect` need Ipopt. See the [Solver Guide](solver-guide.md) for tuning.

---

## N-1 Security

```yaml
n1_security:
  enabled: false                          # master switch
  apply_to_modes: [development, unit_commitment]   # simulation modes (simulation_mode)
  transmission_enabled: true              # line contingencies
  transmission_reserve_factor: 0.70       # pre-contingency loading limit (fraction of rating)
  generation_enabled: true                # generator contingencies
  generation_reserve_type: largest_unit   # or: percentage
  generation_reserve_percentage: 0.15     # used with generation_reserve_type: percentage
```

The values shown are the defaults. Further fields select SCOPF (`scopf_enabled`), corrective actions, N-1-1 depth, screening and transformer/battery contingencies; see [N1SecurityConfig](../reference/config-reference.md#n1securityconfig).

---

## Master Problem

```yaml
master_problem:
  planning_mode: perfect_foresight   # or: myopic (year by year)
  solver_method: monolithic          # or: benders
  representative_days: 5             # days per year used to check operation
  min_day_separation: 5              # minimum days between representative (and critical) days
  critical_days: 3                   # lowest-renewable days modelled too (0 = none)
  storage_firm_hours: null           # battery firm hours in the adequacy rule (null = from data)
  investment_zones: 0                # zones of nodes whose candidates are decided together (0 = per node)
  use_tsam: false                    # TSAM clustering instead of representative days
  use_uc_in_dispatch: false          # unit commitment in development-mode dispatch
  stochastic: false                  # needs stochastic_scenarios in the system

  # MGA / SPORES: near-optimal alternative exploration
  mga:
    enabled: false
    method: mga                      # "mga" (HSJ loop) | "spores" (objectives in turn)
    num_alternatives: 10             # MGA loop, or SPORES capacity_scores
    objectives: []                   # SPORES only; must be empty under MGA
    slack_fraction: 0.05             # cost slack (0.05 = 5 % above optimal)
    investment_threshold: 0.1        # MW counted as "invested" for HSJ scoring
    scoring_algorithm: evolving_average  # SPORES capacity_scores: or relative_deployment
```

These are the defaults. Planning modes, Benders, TSAM and the RE targets are explained in [Master Problem](master-problem.md).

ESFEX offers two near-optimal exploration methods. Both share the cost-slack envelope \(Z \leq (1+\varepsilon) C^*\) but differ in how alternatives are produced:

- **`method: mga`** (default) runs the Hop-Skip-Jump (HSJ) loop `num_alternatives` times. Each iteration minimises the builds, each weighted by the number of earlier plans that used it.
- **`method: spores`** solves the declared objectives in turn (see [SporesObjective](../api/config-schema.md#sporesobjective)). `capacity_scores` is the SPORES loop of Lombardi et al.: `num_alternatives` alternatives, each minimising the builds weighted by scores computed from the plans before it (`scoring_algorithm`). `min_total_build` and `hsj_diversity` give one alternative each.

```yaml
master_problem:
  mga:
    enabled: true
    method: spores
    objectives:
      - capacity_scores      # SPORES loop: num_alternatives alternatives
      - min_total_build      # smallest near-optimal portfolio
    num_alternatives: 3
    scoring_algorithm: evolving_average   # or relative_deployment
    slack_fraction: 0.05
```

With `enabled: true`, `method: spores` and an empty `objectives` list fails validation, and so does `method: mga` with a non-empty list. Results are exported under `/mga/` in the HDF5 file with `/mga.attrs["method"]`, a per-alternative `objective` tag and the Gini coefficients of each alternative's builds among nodes and technologies (see [HDF5 Output Schema § MGA Results](../reference/hdf5-output-schema.md#mgaspores-results)). Alternative 0 (cost-optimal) is used for operational dispatch.

---

## System Configuration

Each entry under `systems` is one power system. The examples below show fragments of a system mapping.

### Demand

```yaml
systems:
  island:
    name: island
    demand_path: demand/island_demand.csv   # one column per node, one row per hour
    demand_scale: 1.0                       # multiplier on all demand
```

`demand_paths` (a list with one single-column file per node) overrides `demand_path`. Relative paths are resolved against the configuration file's folder first, then the working directory. The file is read when the run starts, not by `esfex validate`.

Every simulated year is 8,760 rows. If the file covers fewer years than the horizon, the first year is repeated; to model growth, provide a multi-year file. There is no `demand_growth` key (it is ignored); the master problem and the dispatch both use the file values. File formats are described in [Demand Data](demand-data.md).

### Nodes and buses

ESFEX separates geography from electrical topology:

- A **node** is a geographic aggregation (a region or substation area). Demand files, per-node equipment arrays (`rated_power: [...]`), reserves and the master problem's regional view are indexed by node.
- A **bus** is an electrical connection point inside a node. The operational power flow runs on buses, and equipment attaches to buses. Every node has at least one bus, so there are always at least as many buses as nodes.

**Nodes.** `nodes_connections` is the node adjacency matrix, flattened row by row; entry `(i, j)` is the transfer capacity in MW, `0` means no direct connection. The node count is inferred from its length (√N²) unless `num_nodes` is given.

```yaml
    nodes:
      nodes_connections: [0.0, 80.0,
                          80.0, 0.0]     # 2 nodes, 80 MW between them
      node_coordinates:                  # one {latitude, longitude} per node
        - {latitude: 21.5, longitude: -80.0}
        - {latitude: 21.0, longitude: -80.0}
      node_names: [North, South]
```

Empty per-node lists such as `reserve_static` or `losses` are filled with zeros.

**Buses.** If `buses` is omitted, one bus per node is created at load time (`bus_<i>`, role `load`, `demand_fraction: 1.0`), so `num_buses` equals `num_nodes`. List buses explicitly when a node has several connection points:

```yaml
    buses:
      - {bus_id: bus_0, name: North 110 kV, parent_node: 0, voltage_kv: 110.0, role: load, demand_fraction: 0.6}
      - {bus_id: bus_1, name: North feeder, parent_node: 0, voltage_kv: 110.0, role: load, demand_fraction: 0.4}
      - {bus_id: bus_2, name: North plant,  parent_node: 0, voltage_kv: 110.0, role: connection, demand_fraction: 0.0}
      - {bus_id: bus_3, name: South 110 kV, parent_node: 1, voltage_kv: 110.0, role: load, demand_fraction: 1.0}

    transmission_lines_geo:                   # bus indices are positions in the buses list (0-based)
      - {line_id: l_plant,  from_node: 0, to_node: 0, from_bus: 2, to_bus: 0, capacity_mw: 100.0}
      - {line_id: l_feeder, from_node: 0, to_node: 0, from_bus: 0, to_bus: 1, capacity_mw: 60.0}
      - {line_id: l_ns,     from_node: 0, to_node: 1, from_bus: 0, to_bus: 3, capacity_mw: 80.0, length_km: 56.0}

    generators:
      north_plant:                            # other generator fields omitted
        bus_id_per_node: {0: bus_2}           # node 0 capacity sits on the plant bus
```

Each bus has a `role`:

| Role | Demand | Load shedding | Typical use |
|---|---|---|---|
| `load` (default) | `node demand × demand_fraction` | up to the bus demand | substation feeding load |
| `mixed` | `node demand × demand_fraction` | up to the bus demand | load and generation at the same bus |
| `connection` | none (`demand_fraction` must be `0`) | none | plant, transformer or junction bus |

How demand and equipment are placed:

- **Demand is split per bus.** Each hour, every `load`/`mixed` bus takes `demand_fraction` of its parent node's demand. The fractions of a node's buses must sum to 1; if they don't, they are rescaled at load time with a warning (two `load` buses left at the default `1.0` become `0.5` each). A node whose buses all have `demand_fraction: 0` gets no demand at all, and the loader warns about it.
- **Load shedding is bounded by the bus demand.** Unserved demand at a bus can never exceed the demand on that bus, so it cannot act as a virtual generator.
- **Equipment attaches to buses.** Generator and battery arrays stay per node. Each node's capacity goes to, in order of priority: the bus named in the unit's `bus_id_per_node` (`{node_index: bus_id}`); the bus at the other end of a `transmission_lines_geo` entry whose endpoint is that unit; the bus given by `bus_index` (0-based) if that bus belongs to the node; otherwise the node's first bus in list order. Per-node properties such as efficiencies, ramp rates and costs are copied to every bus of the node.
- When the bus list is exactly one bus per node in node order, no mapping is needed and per-node arrays are used directly.
- A node with no bus cannot serve its demand or host capacity. When there are fewer buses than nodes, the bridge logs a warning naming the bus-less nodes.

**Lines.** A `transmission_lines_geo` entry enters the operational model only if both bus indices are known, through `from_bus`/`to_bus` or a bus endpoint reference (`from_endpoint_type: bus`, `from_endpoint_id: <bus_id>`). A line with only `from_node`/`to_node` is skipped with a warning. A line or transformer whose two ends are the same bus carries no flow and is ignored by the model; loading the configuration logs one warning per system that names them (the Studio validation reports them as errors). When any lines are listed, the bus network is built from them alone and `nodes_connections` does not add operational capacity; without lines and with one bus per node, `nodes_connections` is the network. Missing line reactance is derived from `length_km × dc_power_flow.reactance_per_km / Z_base`, with `Z_base = V² / ac_power_flow.base_mva` and `V` the line's `voltage_kv` (else `dc_power_flow.voltage_level_kv`); 0.01 p.u. if there is no length. Per-unit values are on the `ac_power_flow.base_mva` power base, which the DC flow and losses use too.

**Limits on a group of lines.** The exchange between two areas is usually limited below the sum of the ratings of the lines that join them. `transmission_interfaces` gives that limit in each direction:

```yaml
    transmission_interfaces:                  # Edit → Group Limits… in the Studio
      - name: North-South
        lines: {tie_1: 1, tie_2: -1}          # line_id: 1 counts from_bus → to_bus, -1 the opposite
        transformers: {T4: 1}                 # by name
        limit_mw: 1200                        # in the group's direction
        reverse_limit_mw: 800                 # in the opposite one (default: limit_mw)
```

The limits hold in the master and in the dispatch, and what the master builds on the group's lines raises them by as much. To limit one line by direction, make a group of that line. See [DC-3b](../formulation/dc-power-flow.md#limits-on-a-group-of-lines).

Bus `bus_id` values must be unique within a system. Transformers, AC/DC converters and frequency converters also take `from_bus`/`to_bus`; see the [reference](../reference/config-reference.md#transformerconfig).

### Generators

Existing units go under `generators`, keyed by a unit id. Every list has one entry per node; a unit present at only some nodes has zeros elsewhere.

```yaml
    generators:
      diesel:
        name: Diesel
        type: Non-renewable          # Renewable | Non-renewable | Electrolyzer
        fuel: Diesel                 # key in fuels (Sun / Wind / Water for renewables)
        rated_power: [0.0, 60.0]     # MW per node
        min_power: [0.0, 0.3]        # fraction of rated (unit commitment)
        min_up: [0, 2]               # hours (unit commitment)
        min_down: [0, 2]             # hours (unit commitment)
        ramp_up: [1.0, 0.5]          # fraction of capacity per hour (0 = no limit)
        ramp_down: [1.0, 0.5]
        eff_at_rated: [0.0, 0.35]
        eff_at_min: [0.0, 0.25]
        inertia: [0.0, 2.0]          # H (s)
        start_up_cost: [0.0, 500.0]  # $ per start
        fuel_cost: [0.0, 0.0]        # $/MWh; zero -> computed from fuels (see below)
        fixed_cost: [0.0, 0.0]       # $/MW per year
        maintenance_cost: [0.0, 5.0] # $/MWh
        decommissioning_cost: [0.0, 20000.0]  # $/MW
        invest_cost: [0.0, 900000.0] # $/MW, prices life extension
        life_time: [0, 25]           # years
        initial_age: [0, 10]         # years
        degradation_rate: [0.0, 0.005]  # fraction/year
        bus_id_per_node: {1: bus_3}  # bus of the South node in the example above
```

**Required keys.** `type`, `life_time`, `initial_age`, `degradation_rate`, `decommissioning_cost`, `rated_power`, `min_power`, `min_up`, `min_down`, `ramp_up`, `ramp_down`, `eff_at_rated`, `eff_at_min`, `inertia`, `start_up_cost`, `fuel_cost`, `fixed_cost`, `maintenance_cost` and `invest_cost`. A missing one aborts loading with `Failed to load configuration: '<key>'`. `fuel` defaults to `"None"`, `name` to the unit key. Optional keys: `technology`, `reservable` (whether the unit holds reserve, default true; a [variable renewable](../formulation/operational-dispatch.md) holds none whatever the key says, and the Studio, the Grid Builder and the importers write `false` for the sun, wind and ocean units they create), `Availability` (profile file, see [Availability Profiles](availability-profiles.md)), `frequency_hz`, `current_type`, `bus_id_per_node`, `bus_index`, `in_service_year` ([below](#units-under-construction)) and the reservoir fields below.

**Units.** `fixed_cost` is fixed O&M in $ per MW per year, charged on the power in service (rated power, degraded with age; none past `life_time` unless the master extends the unit's life) whether or not the unit runs; each dispatch window pays its share of the year. `maintenance_cost` (variable O&M) is charged per MWh generated. `min_power` is a fraction of rated power (0–1) and ramp limits are fractions of capacity per hour (0 = no limit); with `resolution_hours` > 1 the allowed change per step is `ramp × resolution_hours` (at most the full capacity). The loader clamps values outside these ranges (`min_power` to 0–1, a negative ramp to 0) and names each one in a warning. `decommissioning_cost` and `invest_cost` are per MW. Investment in new capacity is modelled with `technologies`; a generator's `invest_cost` is used to price life extension.

**Type.** Use `Renewable`, `Non-renewable` or `Electrolyzer`. Case and surrounding spaces are ignored (`renewable`, `non-renewable`), and the labels saved by a translated Studio (`Renovable`, `No renovable`, `Renouvelable`, ...) are read as their English value. Any other value, such as `Thermal`, is logged as a warning and treated as `Non-renewable`.

**Fuel cost and the non-fuel O&M adder.** When the system has a `fuels` block, the loader adjusts every generator whose `fuel` names an entry of that block, whatever its type (a `Renewable` biomass unit pays its fuel too; Sun, Wind and Water have no entry or a price of 0):

1. If `fuel_cost` is missing or all zero, it is computed per node as `price_base / energy_content / eff_at_rated` (the linked technology's `eff_at_rated` is used where the unit's is 0). Nodes with zero efficiency get 0.
2. For gas (`Gas`, `Natural_gas`, `NG`, `LNG`) and diesel (`Diesel`, `Gasoil`) 60 $/MWh, fuel oil (`Fuel_oil`, `Oil`, `HFO`, `Crude`) 55 $/MWh and `Biomass` 20 $/MWh, a fixed non-fuel cost is **added to `maintenance_cost`** at every node with a positive fuel cost. It is a per-MWh stand-in for the capital, fixed and variable O&M the unit's data lack, so it is skipped when the unit has its own fixed O&M (`fixed_cost` > 0, in $/MW per year: the adder would charge it a second time) or its largest `maintenance_cost` is already at least half the adder.

In the example above, with `Diesel: {energy_content: 10.0, price_base: 800.0}`, node 1 gets `fuel_cost` ≈ 228.6 $/MWh and `maintenance_cost` 5 + 60 = 65 $/MWh. To keep your own O&M figures, give the unit a `fixed_cost` or set `maintenance_cost` to at least half the adder (30 $/MWh for diesel). Each unit that receives the adder is named in the run log (INFO level, so in the log file and in the `verbose` console). A non-renewable unit whose fuel is missing from `fuels` and whose fuel cost is zero is reported in a warning, because it would be dispatched for free with zero emissions.

These derived values are for the run only. The Studio shows and saves the file's values, so a project opened and saved there keeps following the `fuels` block when a fuel price changes.

**Optional fields.** Other generator schema fields, such as `fuel_cost_curve`, `droop`, `governor_time_const`, `q_max_mvar`, `q_min_mvar`, `power_factor` and `risk_coefficient`, are read when present and take their schema defaults otherwise.

#### Age, lifetime and retirement

A unit's age in planning year `y` (1-based) is `initial_age + y − 1`. Once the age reaches `life_time` the capacity retires. Where life extension is on (`life_extension: true` on the system, or on the unit, whose own setting overrides the system's), the master problem can keep the capacity through a paid life extension, costing `invest_cost × life_extension_cost_factor` per MW per year. Setting `initial_age: [20]` with `life_time: [25]` makes the unit reach end of life in year 6. See [Master Problem](master-problem.md). A unit that leaves service for good during the horizon is retired the same way, with a `life_time` that ends its service in the year after it leaves, not with an outage window: see [Scheduled Interruptions](scheduled-interruptions.md#a-unit-that-leaves-for-good).

#### Units under construction

A generator or battery that enters service after the first year of the run, such as a plant under construction, gives the calendar year it enters in `in_service_year`, one value per node (`0` = not given):

```yaml
    generators:
      ccgt_new:
        rated_power: [0.0, 380.0]
        life_time: [30, 30]
        initial_age: [0, 0]
        in_service_year: [0, 2028]   # in service from 1 January 2028
```

- **Before that year the unit does not exist**, in the master and in the dispatch: no output, no reserve, no firm capacity, no fixed O&M, and for a reservoir plant or a battery no stored energy.
- **From that year it is a new unit.** Its age, and so its degradation and its retirement, count from the year, whatever the run's first year: `age = year − in_service_year`. `initial_age` is not read at that node.
- **Its investment is not charged.** The decision is already taken; what the master may still decide is modelled with `technologies`.
- **A past year works too**: `in_service_year: [2015]` is the age 10 in a run that starts in 2025 and 15 in one that starts in 2030.

It works in every planning mode but `solver_method: benders`, whose master does not model it: the run stops with an error when a unit enters service after the first year. The log says at the start how many MW enter each year.

#### Reservoir hydro

A generator with `reservoir_capacity` is dispatched against stored water energy:

```yaml
    generators:
      hydro:                                # other generator fields omitted
        reservoir_capacity: [0.0, 5000.0]   # MWh
        reservoir_initial_level: [0.0, 0.6] # fraction
        reservoir_min_level: [0.0, 0.1]
        reservoir_max_level: [0.0, 1.0]
        reservoir_turbine_efficiency: [0.0, 0.9]
        reservoir_inflow_file: data/inflow.csv
        reservoir_spillage_allowed: true
```

Also read: `reservoir_evaporation_rate`, `reservoir_pump_capacity`, `reservoir_pump_efficiency`, `reservoir_invest_cost`, `reservoir_invest_max`, and the minimum-release, cascade and head-dependence fields (`reservoir_min_release`, `cascade_downstream`, `cascade_delay_hours`, `reservoir_head_min_factor`). See [Reservoir Hydro](../formulation/reservoir-hydro.md).

### Technologies (Investment Candidates)

Technologies are what the master problem can build. Each is passed to the schema unchanged, so every [TechnologyConfig](../reference/config-reference.md#technologyconfig) field is read.

```yaml
    technologies:
      solar_new:
        name: Solar PV (new)
        type: Renewable                  # Renewable | Non-renewable
        fuel: Sun
        invest_cost: [700000.0, 700000.0]  # $/MW per node
        invest_max_power: [50.0, 50.0]     # MW per node
        Availability: availability/solar.csv
        eff_at_rated: [1.0, 1.0]
        degradation_rate: [0.005, 0.005]
        lifetime: 25                       # years, a single integer
        fixed_cost: [20000.0, 20000.0]     # $/MW per year
        maintenance_cost: [2.0, 2.0]       # $/MWh
```

Required: `type`, `fuel`, `invest_cost`, `invest_max_power`, `eff_at_rated`, `degradation_rate`, `lifetime`. Capacity built by the master problem becomes a virtual generator in operational dispatch.

The master decides a technology once per node with room for it (`invest_max_power` above 0; 0 means no build there, and a negative value is rejected). At a node with several buses the build and its output are shared among the buses in proportion to the demand each carries (`demand_fraction`; equal parts when none carries demand), so the place of a build inside its node is not a decision of the model. The same holds for `battery_technologies`.

**Construction time.** `lead_time` is the whole number of years a technology takes to build (0 by default: in service in the year it is decided). Everything else the master builds has one too:

```yaml
    technologies:
      nuclear_new:                       # other fields omitted everywhere here
        lead_time: 7                     # years of construction
    battery_technologies:
      li_ion_new:
        lead_time: 1
    nodes:
      transference_lead_time: [5, 3]     # lines, per node: the longer of a line's two ends
    acdc_converters:                     # freq_converters and electrolyzers alike
      - lead_time: 4
    generators:
      hydro:
        reservoir_lead_time: 6           # the reservoir's expansion
    fuel_infrastructure:
      storage_facilities:                # transport_pipelines alike
        tanks:
          fuel_params:
            Diesel:
              lead_time: 2
```

An inter-system link has its own, `lead_time` in `systems_links`, one value per connection. The connection of a [development zone](development-zones.md) takes the time of the node it joins.

- **It enters service later.** In a run that starts in 2025, a nuclear plant built this way is in service from 2032 at the earliest. The log lists the first possible year of each investment that has a construction time, and warns of one that cannot be finished within the run.
- **Its cost is spent in equal parts over the construction years**: 2025 to 2031 for a plant that enters in 2032. `max_annual_investment` counts each part in its year (converters, electrolyzers and fuel infrastructure are not in that budget).
- **It pays interest during construction** at the system's `discount_rate`, on top of `invest_cost`. If your cost source already includes interest during construction, take it out: `invest_cost` is the overnight cost.

The builds in the results are listed in the year they enter service, and the investment cost in the years it is spent. With `planning_mode: myopic` the year a build enters service chooses it, and pays for it with what the budgets of its construction years [have left](master-problem.md#planning-mode). `solver_method: benders` does not model construction times: the run stops with an error. A plant already under construction is an existing unit with an [`in_service_year`](#units-under-construction). The formulation is in [Construction Time](../formulation/capacity-expansion.md#51a-construction-time).

**Fuel cost.** A technology prices its fuel like a generator: if `fuel_cost` is missing or all zero and `fuel` names an entry of `fuels`, the loader sets it per node to `price_base / energy_content / eff_at_rated` (a single `eff_at_rated` value counts for every node). The master problem and the units it builds then pay that cost per MWh. The non-fuel O&M adder is not applied to technologies: it stands in for capital cost, which a technology pays through `invest_cost`. A `Non-renewable` technology that ends with no fuel cost and no `fuel_cost_curve` (no fuel, a fuel missing from `fuels`, or a fuel without `price_base` and `energy_content`) is named in a warning, because the master would build it as free generation.

### Cost curves

A per-node offer curve can replace the flat `fuel_cost` of a technology:

```yaml
    technologies:
      gas_new:                           # other technology fields omitted
        fuel_cost_curve:
          - curve_type: stepwise         # node 0
            blocks:
              - {fraction: 0.4, price: 45.0}
              - {fraction: 0.3, price: 55.0}
              - {fraction: 0.3, price: 75.0}
          - curve_type: linear           # node 1
            price_at_zero: 40.0
            price_at_max: 80.0
```

| `curve_type` | Parameters | Discretisation |
|---|---|---|
| `flat` | `flat_price` | one block |
| `stepwise` | `blocks` of `{fraction, price}` | as given; fractions are rescaled if they do not sum to 1 |
| `linear` | `price_at_zero`, `price_at_max`, `num_segments` | equal blocks priced at their mid-point |
| `exponential` | `base_price`, `scale_factor`, `num_segments` | equal blocks priced at `base_price × exp(scale_factor × mid-point)` |

Missing prices fall back to the scalar `fuel_cost`. A generator `fuel_cost_curve` or battery `discharge_cost_curve` prices that unit in both the dispatch and the master problem. On a technology, the curve prices its output in the master problem (on every bus of the node) and the capacity built from it in the operational dispatch. Details in [CostCurveConfig](../reference/config-reference.md#costcurveconfig).

### Battery Technologies

```yaml
    battery_technologies:
      li_ion_4h:
        name: Li-ion 4h
        invest_cost_power: [180000.0, 180000.0]   # $/MW per node
        invest_cost_energy: [120000.0, 120000.0]  # $/MWh per node
        invest_max_power: [20.0, 20.0]            # MW per node
        invest_max_capacity: [80.0, 80.0]         # MWh per node
        min_duration_hours: 2.0                   # energy/power ratio bounds
        max_duration_hours: 8.0
        efficiency_charge: [0.95, 0.95]
        efficiency_discharge: [0.95, 0.95]
        degradation_rate: [0.01, 0.01]
        lifetime: 15
        throughput_degradation_cost: [1.0, 1.0]   # $/MWh discharged
```

Every [BatteryTechnologyConfig](../reference/config-reference.md#batterytechnologyconfig) field is read. A battery may charge and discharge in the same step where the nodal price is negative, unless what a MWh lost in its round trip costs is above the curtailment cost ([BAT-6](../formulation/operational-dispatch.md#bat-6-charge-and-discharge-share-the-converter)).

### Batteries (Existing)

```yaml
    batteries:
      bess:
        name: BESS
        type: Storage
        capacity: [40.0, 0.0]            # MWh per node
        rated_power: [10.0, 0.0]         # MW
        MaxChargePower: [10.0, 0.0]      # MW
        MaxDischargePower: [10.0, 0.0]   # MW
        efficiency_charge: [0.95, 0.0]
        efficiency_discharge: [0.95, 0.0]
        soc_initial: [0.5, 0.0]          # fraction
        max_DoD: [0.9, 0.0]              # maximum depth of discharge
        life_time: [15, 0]
        initial_age: [0, 0]
        degradation_rate: [0.01, 0.0]
        decommissioning_cost: [0.0, 0.0]
        ramp_up: [0.0, 0.0]              # optional: 0 = no ramp limit
        ramp_down: [0.0, 0.0]
        inertia: [0.0, 0.0]
        fixed_cost: [0.0, 0.0]           # optional: $/MW/year
        maintenance_cost: [0.0, 0.0]
        invest_cost: [0.0, 0.0]
        invest_max_power: [0.0, 0.0]
        bus_id_per_node: {0: bus_0}
```

All keys above except `name`, `type`, `bus_id_per_node`, `ramp_up`, `ramp_down` and `fixed_cost` are required by the loader. Optional: `ramp_up`/`ramp_down` (how fast charge or discharge power may rise or fall, as a fraction of `MaxChargePower`/`MaxDischargePower` per hour; default 0 = no limit), `fixed_cost` ($ per MW of `MaxDischargePower` per year, default 0), `min_duration_hours`/`max_duration_hours` (integers), `spillage`, `reservable` (whether the battery holds reserve, default true; it holds it within its stored energy, for the hours of its node's `reserve_duration`), `inter_period_linking` (whether the master carries its level across the TSAM periods, default true; see [TSAM Clustering](master-problem.md#tsam-clustering)), `current_type`, `bus_index`, `throughput_degradation_cost` (cycling cost per MWh discharged, default 0), `discharge_cost_curve`, `risk_coefficient`, `Availability`. As a legacy alternative, a unit can be written as a system-level `bat_<n>` key with `type: Storage`. Generator keys that batteries do not use (`min_power`, `min_up`, `min_down`, `eff_at_rated`, `eff_at_min`, `start_up_cost`, `fuel_cost`) are reported as unknown keys.

**Availability.** An `Availability` file ([Availability Profiles](availability-profiles.md)) multiplies the battery's charge and discharge power each hour, and the power it can offer as reserve, in the dispatch and in the master problem.

**State of charge.** In operational dispatch the SOC is carried from one window to the next, and a window's own end SOC is free. The year's last window (or the single window of a year without rolling horizon) has a soft floor: each battery must end the year with at least (1 − `soc_end_tolerance`) × its year-start SOC; a shortfall is allowed but priced below load shedding (10 % of VOLL, BAT-5c, `bat_soc_end_floor_*`), so it is refilled from generation, never by shedding load. In the master problem, each representative period ends at the SOC it starts with, at a level the model chooses for each period, or the periods are linked when TSAM inter-period linking is on (for the batteries with `inter_period_linking`, all by default). `soc_initial` is the SOC at the start of each dispatched year; the master does not use it.

### Fuels

```yaml
    fuels:
      Diesel:
        unit: m3
        emission_factor: 0.27      # t CO2 per MWh of fuel (divided by each unit's eff_at_rated)
        energy_content: 10.0       # MWh per unit
        price_base: 800.0          # $ per unit (may be negative)
        price_growth_rate: 0.0     # per year
```

The fuel key must match the generators' `fuel` value exactly; it drives the fuel-cost linking and the non-fuel O&M adder described under [Generators](#generators). `price_growth_rate` grows the fuel's price every year from the first planning year, in every mode: a generator or technology burning the fuel pays its `fuel_cost` × (1 + rate)^(year − first year), whether the loader derived that cost from `price_base` or you set it, and so does the fuel balance when primary energy is on. A unit whose `fuel` is not a key of `fuels` keeps its `fuel_cost` flat, and offer curves (`fuel_cost_curve`) are not grown. Benders decomposition does not grow the units' `fuel_cost` yet. Earlier versions grew only the primary-energy fuel balance. The adder recognises a fuel by its key or its `name`, ignoring case, spaces, `_` and `-` (`Natural_gas`, `Natural Gas` and `NG` are all gas). `emission_factor` and `price_base` default to 0 when omitted.

### Penalties

Penalties price constraint violations and soft limits. Keys are case-insensitive (`LOSS_OF_LOAD` and `CO2_cost`, as written by the Studio, are accepted).

```yaml
    penalties:
      loss_of_load: 10000000.0          # $/MWh unserved (VOLL)
      loss_of_reserve_static: 100.0     # $/MW
      loss_of_reserve_dynamic: 100.0    # $/MW
      loss_of_inertia: 200.0            # $/MW·s
      curtailment_cost: 20.0            # $/MWh curtailed RE (dispatch and master)
      max_curtailment_ratio: 0.05       # cap on curtailment / RE generation (master)
      fre_penetration_loss: 100.0       # $/MWh RE shortfall
      co2_cost: 10.0                    # $/t CO2
      co2_budget_violation: 500.0       # $/t CO2 over budget
      investment_budget_violation: 10.0 # $ per $ over max_annual_investment
      ev_loss: 10000000.0               # $/MWh EV driving not supplied (omit: = loss_of_load)
      rooftop_curtailment: 5.0          # $/MWh
      loss_of_fuel_supply: 100.0
      non_electric_demand_loss: 100.0   # $/unit non-electric fuel demand not served
```

The values shown are the defaults. `max_curtailment_ratio` is an annual, per-system limit in the master problem (monolithic, TSAM, stochastic, MGA, myopic or Benders): each system's curtailment over the year, its representative days weighted to the year, is at most this share of its renewable generation over the year, and single days may curtail more. Curtailment above the limit costs 10⁴ $/MWh, so the master keeps within it whenever it can; when it cannot (existing renewables that must curtail more than the limit allows), the master still solves and a WARNING names each system and year with the excess in GWh/yr. Curtailing existing renewables above the yearly RE growth cap (`MAX_ANNUAL_INCREMENT`) is exempt and only pays `curtailment_cost`. Operational dispatch does not enforce the limit and charges `curtailment_cost` instead. The master charges `curtailment_cost` too, on the curtailment of existing renewables and of the variable renewable technologies it builds, with or without the limit (`max_curtailment_ratio: 1.0` switches the limit off, not the cost). It belongs in `penalties`; a system-level `max_curtailment_ratio` key is ignored.

Any other key under `penalties` is reported as an unknown key when the configuration loads. Older files may contain `curtailment`, `curtailment_excess_penalty`, `re_excess_penalty`, `coupling_slack_penalty`, `transport_congestion`, `storage_violation`, `delay_retirement_per_mw` or `soc_violation`: these were removed because they priced nothing (curtailed RE is priced by `curtailment_cost`, the curtailment limit is hard, the fuel model has no congestion, storage-violation or coupling slacks, no run schedules a delayed retirement, and the batteries' maximum SOC is a firm limit), and can be deleted.

`loss_of_load` should be far above any generation cost so the optimizer prefers expensive dispatch to load shedding.

### Targets and Economic Parameters

```yaml
    co2_budget:
      enabled: true
      annual_budget: 1000000.0           # t CO2/year

    TARGET_RE_PENETRATION: 0.8           # RE share asked for in the last planned year
    # target_re_penetration_by_year: {2030: 0.4, 2050: 0.8}  # targets by year, in its place
    MIN_ANNUAL_INCREMENT: 0.01           # least yearly growth of the share, up to the target
    MAX_ANNUAL_INCREMENT: 0.1            # also the most the renewable share of demand grows a year
    max_annual_investment: 20000000000.0  # $/year investment budget (master)
    budget_scope: investment             # or total: investment + operation, in the plan and the dispatch
    # max_annual_operating_cost: 5.0e8   # $/year operating budget of the dispatch (off when unset)
    discount_rate: 0.05
    life_extension: false                # true: the master may keep units past their life_time
    life_extension_cost_factor: 0.2
    operating_reserve: true              # false: the system requires no static or dynamic reserve
    planning_reserve: false              # true: the master requires firm capacity for the peak × reserve_margin
```

The uppercase names are legacy aliases written by older Studio versions; the lowercase field names (`target_re_penetration`, ...) work too.

A system has two reserves, each with its switch. `operating_reserve`, on by default, is the static and dynamic reserve its nodes require (`reserve_static`, `reserve_dynamic` and, where the static one is 0, `reserve_static_default_ratio` × the node's demand), held in the dispatch and in the master's days. `planning_reserve`, off by default, is the master's [capacity adequacy](master-problem.md#capacity-adequacy): firm capacity for each node's peak × `reserve_margin`, for a plan that must meet an imposed margin. Switched off, a reserve leaves no row and no variable in the model. Which units hold operating reserve is declared per unit (`reservable`). A battery holds it within the energy it stores: the reserve it adds by discharging must be sustained for the hours of its node's `reserve_duration` (`nodes.reserve_duration`, per node, 1 hour by default), from the level the step's schedule leaves above the battery's minimum; the charge it can cut counts too. `reserve_duration: 0` at a node counts the free power of its batteries whatever they store.

Two separate budgets, each per system:

- `max_annual_investment` caps the overnight investment of each build year in the master; each $ over it costs `penalties.investment_budget_violation` (10 $ by default). With `budget_scope: total` the money the year spends on operation (fuel, maintenance, start-ups, fixed O&M, life extension, decommissioning; no modelling penalty and no CO2 price) counts against the same budget, so a build that lowers the fuel bill by more than its cost makes room in it, and the dispatch of each year operates on what the capital the plan pays that year leaves of the budget, at the same price per $ above it. `max_annual_investment: null` means no budget: the master builds no budget row (writing a huge number instead keeps a row whose bound HiGHS warns about). Older files call it `max_annual_system_cost` (or `MAX_ANNUAL_SYSTEM_COST`); that key is read as `max_annual_investment` and the Studio saves it under the new name.
- `max_annual_operating_cost` (off unless set) caps the dispatch's fuel, maintenance and fixed O&M over each year. The year's mid-term run spends it over the whole year, and each window may spend what is left less what that run spends after it (with the fuel supply chain on, the windows share it by demand); spending above it costs 1000 $ per $, so fuel the budget cannot pay for becomes unserved energy, and the runner warns for a year that goes over it. Where it is set it is the dispatch's budget, whatever `budget_scope` says. See [COST-1](../formulation/operational-dispatch.md#annual-operating-budget).

There is no `initial_re_penetration` key: the starting RE share is always computed from existing capacity. The RE target is a planning target, used only in `development` runs; `economic_dispatch` and `unit_commitment` runs apply none. The years that have a target are described in [Master Problem](master-problem.md).

### Power Flow

```yaml
    power_flow_mode: dcopf               # dcopf | dcopf_ac_verify | acopf_soc | acopf_qc | acopf_sdp | acopf_polar | acopf_rect

    dc_power_flow:
      reactance_per_km: 0.4              # Ω/km, for lines without reactance_pu
      voltage_level_kv: 220.0            # kV, for lines without voltage_kv
      slack_bus: 0                       # unless a bus has bus_type: slack
      loss_model: quadratic              # none | linear | pwl | quadratic
```

`power_flow_mode` selects the network formulation; there is no `dc_power_flow.enabled` switch and no transport model. In DC-OPF, flows follow `P_ij = (θ_i − θ_j) / x_ij` on the bus network. `max_angle_diff_deg` applies to the AC-OPF formulations only. `ac_power_flow` holds the AC check and AC-OPF parameters ([ACPowerFlowConfig](../reference/config-reference.md#acpowerflowconfig)). See [DC Power Flow](../formulation/dc-power-flow.md) and [AC Power Flow](../formulation/ac-power-flow.md).

### EV Configuration

```yaml
    ev_categories:
      sedan:
        battery_capacity: 60.0       # kWh per vehicle
        charging_power: 11.0         # kW per vehicle
        v2g_power: 7.0               # kW per vehicle
        v2g_participation: 0.2       # fraction of vehicles offering V2G
        efficiency_charge: 0.95
        efficiency_discharge: 0.92
        min_soc: 0.2
        daily_energy_kwh: 8.0        # default: 12 % of battery_capacity

    ev_quantity:
      sedan: [1000, 500]             # vehicles per node

    EV_initial_soc: [0.5, 0.5]       # per node

    base_patterns:
      sedan: [0.9, 0.9, 0.9, 0.9, 0.9, 0.8, 0.5, 0.2, 0.1, 0.1, 0.1, 0.1,
              0.1, 0.1, 0.1, 0.1, 0.2, 0.4, 0.6, 0.8, 0.9, 0.9, 0.9, 0.9]
```

`base_patterns` holds 24 hourly plug-in values per category; the pattern is rescaled so a vehicle charges `daily_energy_kwh` per day. Fleet size grows along an S-curve set by `max_adoption`, `growth_rate` and `mid_point_fraction`. See [EV Model](../formulation/ev-model.md).

### Sectoral Demand

```yaml
    electric_demand:
      residential:
        criticality: medium        # critical | high | medium | low
        is_flexible: true
        flexibility_ratio: 0.3     # shiftable share
        delay_tolerance: 4         # hours it can move (0 = no shifting)
      industrial:
        criticality: high
      commercial:
        criticality: low
        is_flexible: true
        flexibility_ratio: 0.5
        delay_tolerance: 2

    sector_distribution:
      0: {residential: 0.40, industrial: 0.35, commercial: 0.25}   # node 0
      1: {residential: 0.50, industrial: 0.30, commercial: 0.20}   # node 1

    criticality_penalties: {critical: 1000, high: 100, medium: 10, low: 1}
```

Each node's shares should sum to 1; this is not validated. Shedding priority follows `criticality`, weighted by `criticality_penalties`.

### Other System Sections

| Key | Page |
|---|---|
| `development_zones` | [Development Zones](development-zones.md) |
| `custom_constraints` | [Custom Constraints](custom-constraints.md) |
| `outage_schedule` | [Scheduled Interruptions](scheduled-interruptions.md) |
| `primary_energy_sources`, `fuel_entry_points`, `fuel_infrastructure`, `non_electric_demand`, `conversion_technologies` | [Primary Energy](../formulation/primary-energy.md) |
| `rooftop_solar_config`, `sim_rooftop` | [Rooftop Solar](../formulation/rooftop-solar.md) |
| `electrolyzers` | [Electrolyzer](../formulation/electrolyzer.md) |
| `stochastic_scenarios` | [Stochastic Programming](../formulation/stochastic-programming.md) |
| `transformers`, `acdc_converters`, `freq_converters` | [Reference](../reference/config-reference.md#transformerconfig) |


---

## Multi-System Configuration

```yaml
meta_network:
  systems: [mainland, island]

  systems_links:
    - systems: [mainland, island]
      connections: [[2, 0]]               # [node in mainland, node in island]
      existing_capacity_MW: [50.0]
      max_investment_MW: [200.0]
      investment_cost_per_MW: [500000.0]
      # loss_factor: only for fuel_route links (losses per 100 km)
      distance_km: [90.0]
      cost_per_mw_km: [0.0]               # flow cost, $ per MWh and km
```

`systems_links` is a list. Each list field holds one value per entry of `connections`. All listed systems are merged into a single network, and each link becomes a transmission line in both the master problem and the operational dispatch. The master and the dispatch charge every MWh the link carries, in either direction, `distance_km × cost_per_mw_km` (reported as `line_flow_cost` in the dispatch cost breakdown). The first system in `meta_network.systems` is the primary system; some features (for example development zones) read only the primary system. See [Inter-System Links](../gui/inter-system-links.md).

---

## External System Files

```yaml
# main_config.yaml
meta_network:
  systems: [mainland, island]

systems:
  mainland: mainland_system.yaml      # path, relative to this file
  island: island_system.yaml
```

A system file contains the system mapping itself (`name`, `nodes`, `generators`, ...). Demand and availability paths inside it are resolved at run time against the folder of the main configuration file.

---

## Validation

`load_config()` (and `esfex validate -c <file>`) checks:

- **Required keys and types**, including the keys the loader reads directly from each generator and battery.
- **Ranges and enumerations**, for example `discount_rate` in [0, 1] or `criticality` in `critical | high | medium | low`.
- **Cross-field rules:** systems named in `meta_network` exist; `bus_id` values are unique; a `connection` bus has `demand_fraction: 0`; each node's bus `demand_fraction` values are rescaled to sum to 1 (with a warning); stochastic scenario probabilities sum to 1; MGA `method` and `objectives` agree; linear custom constraints have terms; outage windows have `end_hour > start_hour`.

It does **not** check:

- unknown or misspelled keys: these are listed (as warnings), not rejected;
- the length of per-node arrays against the node count;
- that demand, availability or inflow files exist (they are opened when the run starts).

Common errors:

| Message | Cause | Fix |
|---|---|---|
| `Failed to load configuration: 'life_time'` | A key the loader requires is missing from a generator or battery | Add the key (see [Generators](#generators)) |
| `nodes_connections  Field required` | Old `nodes` format (`adjacency_matrix`) | Use the flattened `nodes_connections` list |
| `Input should be a valid number, unable to parse string as a number` | Text where a number is expected | Remove quotes or fix the value |
| `Input should be greater than or equal to 0` | Value outside its range | Check the value against the reference |
| `Input should be 'Renewable' or 'Non-renewable'` | Invalid technology `type` (case and translated labels are accepted; other words are not) | Use `Renewable` or `Non-renewable` |
| `role='connection' requires demand_fraction=0` | Demand on a connection bus | Set `demand_fraction: 0` or change the role |
| `Duplicate bus_id 'bus_0'` | Two buses share an id | Rename one |
| `System 'x' referenced in meta_network but not defined in systems` | Name mismatch | Fix `meta_network.systems` or `systems` |

```bash
esfex validate -c my_config.yaml
```

Loads and validates the file and prints a summary without starting the optimization.

---

## Complete Example

A two-node island: solar and a battery in the north, a diesel plant in the south, one 80 MW line, and candidate solar and battery technologies. This is a trimmed version of what the Studio exports; layout keys and fields left at their defaults are omitted.

```yaml
simulation_mode: development
date_start: "01/01/2025 00:00"

temporal:
  resolution_hours: 1
  use_rolling_horizon: true
  rolling_horizon_hours: 48
  overlap_hours: 24
  investment_resolution: 8760

solver:
  name: highs
  threads: 4
  time_limit: 10800
  gap: 0.01

master_problem:
  planning_mode: perfect_foresight
  representative_days: 5
  min_day_separation: 5

enable_primary_energy: false

meta_network:
  systems: [island]

systems:
  island:
    name: island
    demand_path: demand/island_demand.csv
    demand_scale: 1.0
    discount_rate: 0.05
    TARGET_RE_PENETRATION: 0.8
    MIN_ANNUAL_INCREMENT: 0.01
    MAX_ANNUAL_INCREMENT: 0.1            # also the most the renewable share of demand grows a year
    max_annual_investment: 20000000000.0
    power_flow_mode: dcopf

    nodes:
      nodes_connections: [0.0, 80.0, 80.0, 0.0]
      node_coordinates:
        - {latitude: 21.5, longitude: -80.0}
        - {latitude: 21.0, longitude: -80.0}
      node_names: [North, South]

    buses:
      - {bus_id: bus_0, name: North 110 kV, parent_node: 0, voltage_kv: 110.0, role: mixed, demand_fraction: 1.0}
      - {bus_id: bus_1, name: South 110 kV, parent_node: 1, voltage_kv: 110.0, role: mixed, demand_fraction: 1.0}

    transmission_lines_geo:
      - {line_id: l0, from_node: 0, to_node: 1, from_bus: 0, to_bus: 1, capacity_mw: 80.0, length_km: 56.0}

    fuels:
      Diesel: {unit: m3, emission_factor: 0.27, energy_content: 10.0, price_base: 800.0}

    generators:
      solar:
        name: Solar PV
        type: Renewable
        fuel: Sun
        Availability: availability/solar.csv
        bus_id_per_node: {0: bus_0}
        rated_power: [20.0, 0.0]
        min_power: [0.0, 0.0]
        min_up: [0, 0]
        min_down: [0, 0]
        ramp_up: [1.0, 0.0]
        ramp_down: [1.0, 0.0]
        eff_at_rated: [1.0, 0.0]
        eff_at_min: [1.0, 0.0]
        inertia: [0.0, 0.0]
        start_up_cost: [0.0, 0.0]
        fuel_cost: [0.0, 0.0]
        fixed_cost: [0.0, 0.0]
        maintenance_cost: [2.0, 0.0]
        decommissioning_cost: [0.0, 0.0]
        invest_cost: [700000.0, 0.0]
        life_time: [25, 0]
        initial_age: [0, 0]
        degradation_rate: [0.005, 0.0]
      diesel:
        name: Diesel
        type: Non-renewable
        fuel: Diesel
        bus_id_per_node: {1: bus_1}
        rated_power: [0.0, 60.0]
        min_power: [0.0, 0.3]
        min_up: [0, 2]
        min_down: [0, 2]
        ramp_up: [0.0, 0.5]
        ramp_down: [0.0, 0.5]
        eff_at_rated: [0.0, 0.35]
        eff_at_min: [0.0, 0.25]
        inertia: [0.0, 2.0]
        start_up_cost: [0.0, 500.0]
        fuel_cost: [0.0, 0.0]          # loader: 800 / 10 / 0.35 ≈ 228.6 $/MWh at node 1
        fixed_cost: [0.0, 0.0]
        maintenance_cost: [0.0, 5.0]   # loader adds 60 $/MWh (diesel non-fuel adder) -> 65
        decommissioning_cost: [0.0, 20000.0]
        invest_cost: [0.0, 900000.0]
        life_time: [0, 25]
        initial_age: [0, 10]
        degradation_rate: [0.0, 0.005]

    batteries:
      bess:
        name: BESS
        type: Storage
        bus_id_per_node: {0: bus_0}
        capacity: [40.0, 0.0]
        rated_power: [10.0, 0.0]
        MaxChargePower: [10.0, 0.0]
        MaxDischargePower: [10.0, 0.0]
        efficiency_charge: [0.95, 0.0]
        efficiency_discharge: [0.95, 0.0]
        soc_initial: [0.5, 0.0]
        max_DoD: [0.9, 0.0]
        life_time: [15, 0]
        initial_age: [0, 0]
        degradation_rate: [0.01, 0.0]
        decommissioning_cost: [0.0, 0.0]
        inertia: [0.0, 0.0]
        maintenance_cost: [0.0, 0.0]
        invest_cost: [0.0, 0.0]
        invest_max_power: [0.0, 0.0]

    technologies:
      solar_new:
        name: Solar PV (new)
        type: Renewable
        fuel: Sun
        Availability: availability/solar.csv
        invest_cost: [700000.0, 700000.0]
        invest_max_power: [50.0, 50.0]
        eff_at_rated: [1.0, 1.0]
        degradation_rate: [0.005, 0.005]
        lifetime: 25
        maintenance_cost: [2.0, 2.0]

    battery_technologies:
      li_ion_4h:
        name: Li-ion 4h
        invest_cost_power: [180000.0, 180000.0]
        invest_cost_energy: [120000.0, 120000.0]
        invest_max_power: [20.0, 20.0]
        invest_max_capacity: [80.0, 80.0]
        min_duration_hours: 2.0
        max_duration_hours: 8.0
        efficiency_charge: [0.95, 0.95]
        efficiency_discharge: [0.95, 0.95]
        degradation_rate: [0.01, 0.01]
        lifetime: 15
        throughput_degradation_cost: [1.0, 1.0]

    penalties:
      loss_of_load: 50000.0
      curtailment_cost: 20.0
      max_curtailment_ratio: 0.05
      fre_penetration_loss: 100.0
      co2_cost: 10.0

    co2_budget:
      enabled: false
```

See the [Configuration Reference](../reference/config-reference.md) for every field.
