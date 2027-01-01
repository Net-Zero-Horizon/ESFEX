# Runner

Module: `esfex.runner`

## Orchestrator

Coordinates multi-year capacity expansion and operational optimization.

```python
class Orchestrator:
    def __init__(
        self,
        config: ESFEXConfig,
        output_dir: Optional[Union[str, Path]] = None,
        config_path: Optional[Union[str, Path]] = None,
    ) -> None
```

**Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `config` | `ESFEXConfig` | (required) | Validated ESFEX configuration object |
| `output_dir` | `Optional[Union[str, Path]]` | `"./results"` | Directory for HDF5 output files and logs |
| `config_path` | `Optional[Union[str, Path]]` | `None` | Path to the original YAML file (for relative path resolution of demand files, availability profiles, etc.) |

**Attributes:**

| Attribute | Type | Description |
|-----------|------|-------------|
| `config` | `ESFEXConfig` | The validated configuration |
| `output_dir` | `Path` | Output directory (created if needed) |
| `primary_system` | `SystemConfig` | All systems of `meta_network.systems` merged into one operational (bus-level) system, used for dispatch. Inter-system links become extra transmission lines |
| `master_system` | `SystemConfig` | The same merged system, used by the master problem: its own copy of the network (`plan_network`), which stays that of the first year |
| `system_name` | `str` | The system names joined with `_` (for example `Island_Mainland`) |
| `state` | `Optional[SimulationState]` | Current simulation state (set during `run()`) |
| `results` | `list[YearResults]` | The years dispatched so far, as `run()` returns them |
| `master_solution` | `Optional[dict]` | Master problem decisions after `run(master_only=True)` (`investments`, `retirements`, `cumulative_capacities`, `re_targets`, each keyed by year), and `operation`: the master's operation on the days it models, per unit and node, as written to [`master/`](../reference/hdf5-output-schema.md#master) of the results file (`days`, and `years` keyed by year; a stochastic master: `scenarios`; empty under Benders and MGA); `None` otherwise |
| `resume_plan` | `Optional[ResumePlan]` | After `run(resume_from=...)`: the checked checkpoint the run resumed from (`phase`, `resume_year`, `master_years`, `dispatch_years`, `forced`, `to_dict()`; see `esfex.io.checkpoint`); `None` otherwise |
| `warnings_summary` | `Optional[WarningsSummary]` | After `run()` (also a failed one): the warnings and errors the run logged, grouped by kind (`total`, `kinds`, `groups`, `text()`, `to_dict()`; see `esfex.api.diagnostics`) |

When development zones are configured, `run()` replaces `primary_system` and `master_system` with the zone-expanded systems.

The constructor also loads plugins (`PluginManager.load_all()`), gives them the config (`PluginManager.apply_config()`: validates each plugin's `plugins.<name>` section and calls `on_config_loaded`; an invalid section raises `ValueError`) and registers their Julia modules.

**Example:**

```python
from esfex import load_config
from esfex.runner import Orchestrator

config = load_config("island.yaml")
orch = Orchestrator(
    config,
    output_dir="./results",
    config_path=Path("island.yaml"),
)
```

### run

```python
def run(
    self,
    years: Optional[int] = None,
    start_year: Optional[int] = None,
    master_only: bool = False,
    dispatch_years: Optional[Iterable[int]] = None,
    resume_from: Optional[Union[str, Path]] = None,
    force_resume: bool = False,
    keep_arrays: bool = False,
) -> list[YearResults]
```

Execute the full simulation: Master Problem (capacity expansion) followed by year-by-year operational dispatch.


**Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `years` | `Optional[int]` | `25` | Number of years to simulate |
| `start_year` | `Optional[int]` | year of `date_start` | Label of the first simulated year. When given, the date labels start on `date_start`'s day and time in this year. It only relabels: it does not select demand rows, and the Feb 29 rows dropped from leap-year data are those of `date_start`'s calendar |
| `dispatch_years` | `Optional[Iterable[int]]` | all years | Run the operational dispatch only for these horizon years (labels); the others are skipped, each year keeps its own data block (year index × 8760 h) and the master problem still plans the whole horizon; the transmission and converter capacity it builds in skipped years still reaches the dispatched ones. In `unit_commitment` mode the first of them is dispatched instead of the first horizon year. `ValueError` for a year outside the horizon. Without it, the `ESFEX_OPS_ONLY_YEARS` environment variable is read |
| `master_only` | `bool` | `False` | Stop after the Master Problem (step 10 below): the decisions are left in `master_solution`, the HDF5 file (system configuration, the master's operation in `master/` and its diagnostics) is finalized, plugins are torn down and an empty list is returned. Needs `simulation_mode: development` (`ValueError` otherwise) |
| `resume_from` | `Optional[str \| Path]` | `None` | Results file of an interrupted myopic `development` run to continue (see [Resuming an Interrupted Run](../user-guide/cli.md#resuming-an-interrupted-run)): the run takes the years, start year and dispatch years of that run (`years` / `start_year` may be left out; given, they must match), drops the unfinished year from the file, restores the state from its checkpoint and continues from the first year not completed, appending to that file. Not with `master_only` or `dispatch_years` (`ValueError`) |
| `force_resume` | `bool` | `False` | With `resume_from`: continue although the configuration, its input files or the ESFEX version changed since the checkpoint was written (each difference is logged as a warning) |

| `keep_arrays` | `bool` | `False` | Keep every dispatched year's hourly results in the returned list. By default a year's hourly results are dropped from memory once the year is in the results file, so the memory of a run does not grow with its years (see [YearResults](#yearresults)) |

**Returns:** `list[YearResults]` -- One result object per simulated year (resumed: per year this call dispatched): the year's totals and decisions, and with `keep_arrays` its hourly results too.

In `unit_commitment` mode only the first year is run, whatever `years` is.

**Failure modes:**

- Raises `RunAbortedError` (a `RuntimeError`, in `esfex.runner`) if the Master Problem finds no plan; plugins are torn down and nothing is dispatched. It used to return an empty list, so `esfex run` reported success and exited 0.
- Raises `RuntimeError` if no operational window of a year solves.
- Any other exception raised while running a year is logged and re-raised.
- Raises `esfex.io.checkpoint.ResumeError` (its `errors` are `ApiError` records with the codes listed under [Resuming an Interrupted Run](../user-guide/cli.md#resuming-an-interrupted-run)) when `resume_from` cannot be resumed; nothing is loaded or written.

**Checkpoints:** a myopic `development` run (not `master_only`) writes `<results stem>.checkpoint.json` next to its results file when it starts, after every master year, when the plan is complete, after every dispatched year and at the end (see [Checkpoint of a Myopic Run](../reference/hdf5-output-schema.md#checkpoint-of-a-myopic-run)). The case's fingerprint (configuration hash, input files' SHA-256) is taken in the constructor, before plugins adjust the configuration. A checkpoint that cannot be written is logged as a warning and the run goes on.

**Warnings:** the WARNING and ERROR records logged during the run (the Julia models' `@warn` lines included) are grouped by kind. At the end, after a failure too, `run()` logs a summary as a milestone (shown by the `basic` console, which hides warnings), keeps it in `warnings_summary` and writes it to [`/diagnostics/warnings`](../reference/hdf5-output-schema.md#diagnosticswarnings). Inside `esfex run` the collection starts with the configuration load and those warnings are included. A resumed run starts from the counts its checkpoint holds.

**Workflow** (plugins are already loaded by the constructor):

1. **`pre_simulation`** plugin hook
2. Load demand data for all years (`_load_demand()`)
3. Generate EV charging profiles with S-curve growth (`_generate_ev_demand()`)
4. **`post_demand_loaded`** plugin hook (plugins may modify demand arrays)
5. Create sectoral demand distribution (`_create_sectoral_demand()`)
6. Preload availability profiles into cache (`_preload_availability_profiles()`)
7. Expand development zones if configured (`expand_config_with_zones()`)
8. Generate rooftop solar profiles if configured
9. Initialize HDF5 output file
10. **Step 1: Master Problem** (development mode only)
    - **`pre_master_problem`** plugin hook
    - Solve capacity expansion: all years at once (`planning_mode: perfect_foresight`) or one year at a time (`myopic`)
    - **`post_master_problem`** plugin hook
11. **Step 2: Operational Dispatch** (year by year)
    - For each year:
        - Apply investment decisions from Master Problem
        - Build cumulative unit configuration (`_build_config_from_cumulative()`)
        - Rebuild generator/battery name lists for HDF5 alignment
        - **`pre_year`** plugin hook
        - Run rolling horizon dispatch (`_run_operational_dispatch()`)
        - Compute derived metrics (capacity factor, operating cost, LCOE)
        - Export year to HDF5
        - **`post_year`** plugin hook (receives the HDF5 file open in append mode)
        - Drop the year's hourly results from memory (unless `keep_arrays`)
12. Finalize HDF5 file
13. **`post_simulation`** plugin hook
14. `PluginManager.teardown_all()`

**Example:**

```python
results = orchestrator.run(years=25, start_year=2025)

for yr in results:
    print(f"Year {yr.year}: ${yr.objective:,.0f}")
    print(f"  RE penetration: {yr.re_penetration:.1%}")
    print(f"  Load shedding: {yr.load_shed:.1f} MWh")
    print(f"  Emissions: {yr.emissions:.0f} tCO2")

# The hourly results are in the results file
import h5py

with h5py.File(results[0].results_file, "r") as f:
    generation = f[f"detailed_results/year_{results[0].year}_threshold_0/generation"]
    print(list(generation))
```

### Plugin Hooks

The Orchestrator dispatches hooks to all loaded plugins at key points in the pipeline. Plugins are discovered from `~/.esfex/plugins/` and from the directories in the `ESFEX_PLUGIN_PATH` environment variable, and loaded via the `PluginManager`. The runner does not scan a project's `.esfex/plugins/` directory (it logs a warning if one exists). Each hook call is wrapped in `try/except` so a broken plugin is logged but never crashes the core simulation. Hooks are called with keyword arguments.

| Hook | Timing | Arguments |
|------|--------|-----------|
| `pre_simulation` | Before any computation | `config`, `output_dir` |
| `post_demand_loaded` | After demand loading | `base_demand`, `ev_demand`, `total_demand`, `config` |
| `pre_master_problem` | Before Master Problem solve | `config`, `years` |
| `post_master_problem` | After Master Problem solve | `investments`, `retirements`, `config` |
| `pre_year` | Before each year's dispatch | `year`, `year_idx`, `units_config`, `config` |
| `post_year` | After each year is written to HDF5 | `year`, `result`, `hdf5_file` (open `h5py.File`, or `None` if h5py is missing), `output_dir`, `config` |
| `post_simulation` | After the HDF5 file is finalized | `results` (what `run()` returns: each year's totals and decisions; the hourly results are in the file), `hdf5_path`, `output_dir`, `config` |

See `esfex.plugins.protocol.ESFEXPlugin` for the full hook API.

### Internal Methods

These methods are called internally during `run()` but are documented for subclass extension:

| Method | Description |
|--------|-------------|
| `_load_demand(years, start_year)` | Load base demand for all years from file |
| `_generate_ev_demand(num_nodes, total_hours, ...)` | Generate S-curve EV profiles |
| `_create_sectoral_demand(total_demand)` | Distribute demand into sectors |
| `_preload_availability_profiles(num_nodes)` | Cache all availability files at startup |
| `_solve_master_problem(years_range, demand, ...)` | Solve strategic capacity expansion |
| `_run_operational_dispatch(year, demand, ...)` | Rolling horizon dispatch for one year |
| `_solve_window(year, window, demand, hours, num_nodes, boundary_conditions, ...)` | Solve a single dispatch window |
| `_build_config_from_cumulative(units, caps)` | Build unit config with investments applied |
| `_rebuild_unit_names(units_config)` | Rebuild name lists to match Julia ordering |
| `_compute_derived_metrics(result)` | Compute capacity factor, operating cost, LCOE and selling prices (in place) |
| `_calculate_initial_re_penetration(first_year_demand)` | Estimate initial RE penetration from existing capacity |
| `_apply_transfer_investments(investments)` | Apply the master's transmission investments to the dispatch network: each corridor's MW go to its lines in proportion to their capacity, or, with no line, to the rating of its transformers |
| `_extract_year_demand(total_demand, y_idx, hours)` | Slice year-specific demand from multi-year array |
| `_initialize_hdf5(path, ...)`, `_append_year_to_hdf5(path, result)`, `_finalize_hdf5(path)` | Write the results file ([HDF5 Output Schema](../reference/hdf5-output-schema.md)) |

---

## SimulationState

Tracks simulation state across years and rolling horizon windows.

```python
@dataclass
class SimulationState:
    year: int
    base_year: int
    units_config: dict[str, Any]
    boundary_conditions: dict[str, Any] = field(default_factory=dict)
    cumulative_investments: dict[str, Any] = field(default_factory=dict)
    cumulative_retirements: dict[str, Any] = field(default_factory=dict)
    primary_energy_capacities: dict[str, Any] = field(
        default_factory=lambda: {"storage": {}, "transport": {}}
    )
```

**Fields:**

| Field | Type | Description |
|-------|------|-------------|
| `year` | `int` | Current simulation year |
| `base_year` | `int` | First year of the simulation |
| `units_config` | `dict[str, Any]` | Current unit configuration (includes investment adjustments) |
| `boundary_conditions` | `dict[str, Any]` | Rolling horizon boundary state (battery SOC, generator status) |
| `cumulative_investments` | `dict[str, Any]` | Accumulated investment decisions up to current year |
| `cumulative_retirements` | `dict[str, Any]` | Accumulated retirement decisions up to current year |
| `primary_energy_capacities` | `dict[str, Any]` | Primary energy storage and transport capacity state |

---

## YearResults

Complete results for one simulation year, including all optimization variables, derived metrics, and scalar summaries.

**What `run()` returns.** A year is whole while it is dispatched, written to the results file and handed to the `post_year` hook. Then its hourly results are dropped from memory: in the list `run()` returns, every array, and every dict or list of arrays, reads `None`, and `arrays_released` is `True`. What stays are the scalars ([System-Level Scalars](#system-level-scalars), `year`, `objective`, `solve_time`, `feasible`, `n1_security_cost`), `investments`, `retirements`, `cost_breakdown`, `master_line_losses`, `dispatch_line_losses` and `failed_windows`. The hourly results are read from `results_file` ([HDF5 Output Schema](../reference/hdf5-output-schema.md), `esfex.load_results`). `run(keep_arrays=True)` keeps them in memory, at the cost of each year's arrays until the run ends; `esfex.solve_dispatch` (one year) always does.

Per-node arrays are at node level: when the operational network has buses that differ from the nodes, the runner aggregates bus results to nodes (sum for quantities, `gen_status` included: units online; max for `prices` and `voltage_angle`). Exceptions are noted in the tables below. With a rolling horizon the hour axis covers the year once (overlap hours are dropped), also for the `power_flow` and N-1 dual series; a key missing from a window (no binding dual there) is zero-filled for that window's steps. The scalars (`objective`, `emissions`, `load_shed`, `total_generation`, `total_demand`) and `cost_breakdown` likewise add up each window's committed steps only ([Result Stitching](../formulation/operational-dispatch.md#104-result-stitching)). A window that failed to solve keeps its steps in the hour axis as NaN, in every array and series (derived metrics included), and adds nothing to the scalars.

```python
@dataclass
class YearResults:
    year: int
    objective: float
    solve_time: float
    feasible: bool
    ...
```

### Core Fields

| Field | Type | Shape | Description |
|-------|------|-------|-------------|
| `year` | `int` | scalar | Simulation year |
| `objective` | `float` | scalar | Total system cost ($) |
| `solve_time` | `float` | scalar | Total solve time (seconds) |
| `feasible` | `bool` | scalar | Whether all windows were feasible |
| `failed_windows` | `list[int]` | — | Dispatch windows that failed to solve (1-based); their steps are NaN |
| `dispatched_steps` | `int` | scalar | Steps of the year with a dispatch (the steps the scalars cover) |
| `year_steps` | `int` | scalar | Steps in the year |
| `dispatched_mask` | `Optional[np.ndarray]` | `(hour,)` | Whether each step's window solved; `None` when all did |

### Generation Arrays

| Field | Type | Shape | Description |
|-------|------|-------|-------------|
| `gen_output` | `Optional[np.ndarray]` | `(gen, node, hour)` | Generator output (MW) |
| `gen_status` | `Optional[np.ndarray]` | `(gen, node, hour)` | Units online (UC mode; 0/1 for a single-unit plant; 0 for a variable renewable or a hydro unit, which are not committed and get no HDF5 dataset) |
| `gen_startup` | `Optional[np.ndarray]` | `(gen, node, hour)` | Units started |
| `curtailment` | `Optional[np.ndarray]` | `(gen, node, hour)` | RE curtailment (MW); summed over generators when written to HDF5 |

### Storage Arrays

| Field | Type | Shape | Description |
|-------|------|-------|-------------|
| `bat_charge` | `Optional[np.ndarray]` | `(bat, node, hour)` | Charging power (MW) |
| `bat_discharge` | `Optional[np.ndarray]` | `(bat, node, hour)` | Discharging power (MW) |
| `bat_soc` | `Optional[np.ndarray]` | `(bat, node, hour)` | State of charge (MWh) |
| `bat_spillage` | `Optional[np.ndarray]` | `(bat, node, hour)` | Battery spillage (MW) |

### Reserve and Reliability Arrays

| Field | Type | Shape | Description |
|-------|------|-------|-------------|
| `reserve_static` | `Optional[np.ndarray]` | `(node, hour)` | Static reserve (MW) |
| `reserve_dynamic` | `Optional[np.ndarray]` | `(node, hour)` | Dynamic reserve (MW) |
| `loss_of_reserve_static` | `Optional[np.ndarray]` | `(node, hour)` | Static reserve deficit (MW) |
| `loss_of_reserve_dynamic` | `Optional[np.ndarray]` | `(node, hour)` | Dynamic reserve deficit (MW) |
| `load_shed_array` | `Optional[np.ndarray]` | `(node, hour)` | Load shedding (MW) |
| `co2_emissions` | `Optional[np.ndarray]` | `(node, hour)` | CO2 emission rate (tCO2/h); × `resolution_hours` for tonnes per step |
| `loss_of_inertia` | `Optional[np.ndarray]` | `(hour,)` | System inertia deficit (labelled GW*s in the HDF5 file) |

### Network and Prices

| Field | Type | Shape | Description |
|-------|------|-------|-------------|
| `power_flow` | `Optional[dict]` | `{(from_bus, to_bus): array}` | Line power flows (MW), keyed by operational bus pair (not aggregated to nodes); parallel lines and transformers between the same two buses are summed |
| `voltage_angle` | `Optional[np.ndarray]` | `(node, hour)` | Voltage angles (rad), computed from the DC flows; the AC formulation's own angles in the polar and rectangular ACOPF modes; `None` in the relaxations (SOC, QC, SDP) |
| `voltage_magnitude` | `Optional[np.ndarray]` | `(bus, hour)` | Voltage magnitude (p.u.), ACOPF modes only |
| `reactive_generation` | `Optional[np.ndarray]` | `(gen, bus, hour)` | Reactive power (MVAr), ACOPF modes only |
| `ac_power_flow` | `Optional[dict]` | | AC power flow verification of the DC dispatch: buses, branches, voltage limits and `series`, the per-step results the file's [`ac_power_flow/`](../reference/hdf5-output-schema.md#ac_power_flow) holds; `None` without the verification |
| `transfer_investment` | `Optional[dict]` | `{(from,to): float}` | Transmission investment (MW) |
| `prices` | `Optional[np.ndarray]` | `(node, hour)` | Nodal prices ($/MWh, dual of power balance) |
| `price_energy_component` | `Optional[np.ndarray]` | `(hour,)` | Mean of `prices` over nodes ($/MWh) |
| `price_congestion_component` | `Optional[np.ndarray]` | `(node, hour)` | `prices` minus the energy component ($/MWh) |
| `demand` | `Optional[np.ndarray]` | `(hour, node)` | Gross demand for the year (MW): base demand, plus EV demand when EV optimisation is off. Rooftop generation is not subtracted here (it is subtracted only from the demand sent to the dispatch model) |
| `rooftop_generation` | `Optional[np.ndarray]` | `(hour, node)` | Behind-the-meter rooftop solar (MW), diagnostic only |

### EV Variables

| Field | Type | Shape | Description |
|-------|------|-------|-------------|
| `ev_charging` | `Optional[np.ndarray]` | `(node, hour)` | EV charging demand (MW) |
| `ev_v2g` | `Optional[np.ndarray]` | `(node, hour)` | V2G discharge (MW) |
| `ev_soc` | `Optional[np.ndarray]` | `(node, hour)` | EV fleet SOC (MWh) |
| `ev_loss` | `Optional[np.ndarray]` | `(node, hour)` | Unmet EV demand (MW) |

### Investment and Retirement

| Field | Type | Description |
|-------|------|-------------|
| `investments` | `dict[str, float]` | Year-specific investment decisions from Master Problem |
| `retirements` | `dict[str, float]` | Year-specific retirement decisions |
| `gen_investment_array` | `Optional[np.ndarray]` | Generator investment `(gen, node)` in MW |
| `bat_investment_power` | `Optional[np.ndarray]` | Battery power investment `(bat, node)` in MW |
| `bat_investment_capacity` | `Optional[np.ndarray]` | Battery energy investment `(bat, node)` in MWh |

### Derived Metrics

| Field | Type | Shape | Description |
|-------|------|-------|-------------|
| `capacity_factor` | `Optional[np.ndarray]` | `(gen, node, hour)` | Generator capacity factors |
| `operating_cost` | `Optional[np.ndarray]` | `(gen, node, hour)` | Hourly operating cost ($/MWh), without investment |
| `lcoe` | `Optional[np.ndarray]` | `(gen, node)` | Levelized cost of the year ($/MWh), with the annuities of what the master built; NaN without energy |
| `bat_capacity_factor` | `Optional[np.ndarray]` | `(bat, node, hour)` | Battery capacity factors |
| `bat_lcoe` | `Optional[np.ndarray]` | `(bat, node)` | Battery LCOE of the year ($/MWh discharged) |
| `fuel_for_power` | `Optional[dict]` | `{unit: (node, hour)}` | Fuel burnt by each fuel-coupled unit (fuel units per step), keyed by unit name; `None` without primary energy. Written to `primary_energy/fuel_for_power/` |
| `technology_selling_prices` | `Optional[dict]` | `{dataset_name: dict}` | Selling-price data per generator, keyed by its HDF5 dataset name (`/` replaced, homonyms suffixed ` (1)`, ` (2)`, ...): `prices_weights`, `total_generation` (MWh), `total_revenue` ($), `average_selling_price`, `technology_type` |

Formulas: [Results Export § Derived Metrics](../user-guide/results-export.md#derived-metrics).

### Primary Energy and N-1 Security

| Field | Type | Description |
|-------|------|-------------|
| `primary_energy` | `Optional[dict]` | Primary energy results merged over windows (committed steps only, per period of `primary_energy_resolution` hours from the start of the year): `{section: {fuel: array}}` plus cost totals (summed over each window's committed steps) and `fuel_for_power` |
| `n1_gen_reserve_duals` | `Optional[np.ndarray]` | `(hour,)` dual of the generation N-1 constraint |
| `n1_trans_reserve_duals` | `Optional[dict]` | Duals of the transmission N-1 constraints |
| `n1_binding_contingencies` | `Optional[list]` | Binding contingency IDs |
| `n1_security_cost` | `float` | Cost of N-1 security ($): objective with N-1 minus objective without it, both over each window's committed (kept) steps, summed over the year; `0.0` unless `n1_security.compute_security_cost` is on |

### System-Level Scalars

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `emissions` | `float` | `0.0` | Total CO2 emissions (tonnes; step rates × `resolution_hours`) |
| `re_penetration` | `float` | `0.0` | Renewable energy penetration fraction |
| `load_shed` | `float` | `0.0` | Total unserved energy (MWh) |
| `total_generation` | `float` | `0.0` | Total energy generated (MWh) |
| `total_demand` | `float` | `0.0` | Total demand (MWh) |
| `results_file` | `Optional[str]` | `None` | The HDF5 results file the year is written to |
| `arrays_released` | `bool` | `False` | `True` once the year's hourly results were dropped from memory (`run()` without `keep_arrays`): they are in `results_file` |
| `master_re_target` | `float` | `0.0` | RE target the dispatch used this year: the master's target of the year (0 in a year without one), capped at what the year's plan can deliver. In a multi-system run the dispatch has a target per system; this is their mean weighted by each system's demand |

### Cost Breakdown

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `cost_breakdown` | `Optional[dict]` | `None` | Per-component decomposition of the annual system cost (fuel, O&M, CO2, investment, penalties, etc.). Contains the cost components plus `total` (their sum; `pe_electrolyzer_cost`, `v2g_compensation` and `operating_budget_excess` are reporting entries outside it). See [HDF5 Output Schema — cost_breakdown](../reference/hdf5-output-schema.md#cost_breakdown) for the full list of fields. `None` when cost decomposition is not available. |

### Reservoir Hydroelectric

| Field | Type | Shape | Description |
|-------|------|-------|-------------|
| `reservoir_level` | `Optional[np.ndarray]` | `(gen, node, hour)` | Reservoir storage level at the start of each hour (MWh) |
| `reservoir_spillage` | `Optional[np.ndarray]` | `(gen, node, hour)` | Reservoir spillage (MW) |
| `reservoir_pump` | `Optional[np.ndarray]` | `(gen, node, hour)` | Pump-storage pumping (MW) |
| `reservoir_invest_capacity` | `Optional[np.ndarray]` | `(gen, node)` | Reservoir capacity investment (MWh) |
