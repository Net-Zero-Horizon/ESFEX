# CLI Reference

All commands are accessed through the `esfex` entry point, built with [Typer](https://typer.tiangolo.com/) and formatted with [Rich](https://rich.readthedocs.io/). `python -m esfex <command>` is equivalent and does not depend on the `esfex` script being on `PATH`.

## Commands Overview

| Command | Description |
|---------|-------------|
| `esfex run` | Run the optimization model |
| `esfex validate` | Load and validate a configuration file |
| `esfex summary` | Summarise a results file: per-year costs, RE share, shedding, builds, warnings |
| `esfex export` | Export an HDF5 results file to CSV, Excel or JSON |
| `esfex studio` | Launch the GIS-based Studio |
| `esfex grid` | Build a system from open grid data without the Studio (fetch, build, demand, availability, export) |
| `esfex import pypsa` | Write a PyPSA network as an ESFEX project, with a report of what was not translated |
| `esfex import osemosys` | Write an OSeMOSYS model's electricity part as an ESFEX project, with a report of what was not translated |
| `esfex precompile` | Compile the ESFEX Julia package ahead of the first run |
| `esfex info` | Show version, Julia status, solvers and data |
| `esfex add-solver` | Install an optional solver (Gurobi, CPLEX, CBC, SCIP, Xpress) |
| `esfex remove-solver` | Remove an optional solver installed with `add-solver` |
| `esfex list-solvers` | Show which solvers ESFEX can use |
| `esfex plugin` | Manage plugins (list, install, trust, uninstall, enable, disable) |
| `esfex mcp` | Serve ESFEX to AI agents over MCP: the `--json` commands as tools, runs as jobs |
| `esfex train-demand-model` | Train the demand-estimation ML model |
| `esfex build-demand-dataset` | Download and consolidate hourly demand data |

`run`, `validate`, `summary`, `info`, the `grid` commands and the `import` commands take `--json` to print one JSON object for scripts and agents instead of text; see [Using ESFEX from Scripts and Agents](scripts-and-agents.md). `esfex mcp` offers the same commands to an agent as MCP tools.

`pip install esfex` also creates `esfex-studio`, a launcher equivalent to `esfex studio` with no options. On Windows it opens the Studio without a console window.

---


## `esfex run`

```bash
esfex run -c CONFIG [OPTIONS]
esfex run -c CONFIG --resume [RESULTS.h5] [--force-resume]
```

### Options

| Option | Short | Type | Default | Description |
|--------|-------|------|---------|-------------|
| `--config` | `-c` | Path | *required* | Path to the YAML configuration file |
| `--mode` | `-m` | String | value in config | Overrides `simulation_mode`: `development`, `unit_commitment` or `economic_dispatch`. The schema default is `development`. |
| `--solver` | `-s` | String | value in config | Overrides `solver.name`: `highs`, `cbc`, `glpk`, `gurobi`, `cplex`, `scip`, `xpress`, `clarabel`, `scs`, `ipopt`. The schema default is `highs`. |
| `--output` | `-o` | Path | `./results` | Output directory (created if missing). Relative to the current directory; a run started from the Studio passes the project's own `results` folder instead |
| `--years` | `-y` | Integer | `25` | Number of years to simulate. `unit_commitment` mode always runs a single year. |
| `--start-year` | | Integer | year of `date_start` | Label of the first simulated year. The date labels then start on `date_start`'s day and time in this year. Demand is still read from the first row, and the Feb 29 rows dropped from leap-year data are those of `date_start`'s calendar |
| `--mid-term-resolution` | | Integer (≥ 1) | value in config | Overrides `temporal.mid_term_resolution_hours`: the time step (hours) of the year's mid-term run that sets the reservoir levels of the rolling windows and their part of a growth cap of the renewable share and of an operating budget. `24` = daily means, `1` = hourly |
| `--verbose` | `-v` | Flag | off | Debug-level console logging, solver output on, and the configuration summary table |
| `--dry-run` | | Flag | off | Load and validate the configuration and check that its data files exist, then exit without starting Julia |
| `--json` | | Flag | off | At the end print one JSON object on stdout (status, results file, wall time, warnings, KPIs of the last year); everything else goes to stderr. See [Using ESFEX from Scripts and Agents](scripts-and-agents.md#esfex-run-json) |
| `--resume` | | Flag | off | Continue an interrupted myopic run from the first year it did not complete, in its own results file: `RESULTS.h5` when given, otherwise the newest results file of this configuration in the output directory. See [Resuming an Interrupted Run](#resuming-an-interrupted-run) |
| `--force-resume` | | Flag | off | With `--resume`: continue although the configuration, its input files or the ESFEX version changed since the run started. Each difference is logged as a warning |

`--mode` and `--solver` must be one of the values listed (the solver name is case-insensitive); anything else stops the command with exit code 2 before the configuration is loaded. The CLI does not check that the solver is installed: one that is not (see [`list-solvers`](#esfex-list-solvers)) fails when the first model is solved.

### Examples

```bash
# Run with the mode and solver from the config
esfex run -c my_system.yaml

# 10-year simulation with verbose output
esfex run -c my_system.yaml -y 10 -v

# Use Gurobi (installed with `esfex add-solver gurobi`) and a custom output directory
esfex run -c my_system.yaml -s gurobi -o ./gurobi_results

# Dry run: check that the configuration loads, show the summary table
esfex run -c my_system.yaml --dry-run -v

# Unit commitment mode (MIP with binary commitment variables)
esfex run -c my_system.yaml -m unit_commitment

# Continue the newest myopic run of my_system in ./results after a crash
esfex run -c my_system.yaml --resume

# ... or a given results file; --dry-run only says whether (and where) it would resume
esfex run -c my_system.yaml --resume results/my_system_29102026_1430.h5 --dry-run
```

### Output

Everything is written into the output directory (`./results` by default):

- **HDF5 results**: `<config_stem>_<ddmmyyyy>_<HHMM>.h5`, e.g. `my_system_29102026_1430.h5` for `my_system.yaml` started at 14:30 on 29 October 2026. Each run creates a new file (a run continued with [`--resume`](#resuming-an-interrupted-run) appends to its own). The layout is described in the [HDF5 Output Schema](../reference/hdf5-output-schema.md).
- **MGA / SPORES alternatives**: when `master_problem.mga.enabled` is true, the alternatives go into the same HDF5 file, under the `mga/` group.
- **Checkpoint** (myopic `development` runs): `<config_stem>_<ddmmyyyy>_<HHMM>.checkpoint.json` next to the results file, for [`--resume`](#resuming-an-interrupted-run).
- **Log file**: `logs/optimization_<YYYYmmdd_HHMMSS>.log`, always at DEBUG level.

How much appears on the console is set by `logging.console_level` in the configuration:

| `console_level` | Console output |
|-----------------|----------------|
| `basic` (default) | Progress milestones only; warnings are suppressed |
| `verbose` | All INFO messages |
| `debug` | Everything, including DEBUG |

The solver log is shown when `solver.verbose` is `true`, whatever the `console_level`. `--verbose` forces `debug` and turns the solver log on, regardless of the configuration.

Messages from the Julia models (logger `esfex.julia`) follow the same rules: Benders iterations (lower and upper bound, gap) and the master's line limits (the plan of two days that tells which ones to start with, and the branches found over their limit before the master is solved again) are milestones and also show in `basic`, other Julia INFO lines from `verbose` on, Julia warnings as warnings.

#### Console Output

With `--verbose`, the run starts with a header that echoes the command-line options, followed by the configuration summary:

```
ESFEX - Power System Optimization
Configuration: island_system.yaml
Mode: unit_commitment
Solver: (from config)

        Configuration Summary
┏━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━┓
┃ Setting             ┃ Value           ┃
┡━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━┩
│ Simulation Mode     │ unit_commitment │
│ Solver              │ highs           │
│ Systems             │ island          │
│   island nodes      │ 3               │
│   island generators │ 5               │
│   island batteries  │ 2               │
│ Rolling Horizon     │ True            │
│ Primary Energy      │ False           │
│ N-1 Security        │ False           │
└─────────────────────┴─────────────────┘
```

!!! note
    The `Mode:` and `Solver:` header lines show what was passed with `-m` / `-s`, or `(from config)` when the option was omitted; the summary table shows the mode and solver that are actually used.

Each simulated year then logs a result line of the form:

```
Year 2025 completed: objective=$8,234,567
  → RE=62.3% | cost=$8,234,567 | gen=245,120MWh | shed=0.0MWh
```

and the run ends with:

```
Optimization completed successfully!
Results saved to: results
```

Before that, a run that logged warnings or errors prints a summary of them, grouped by kind, most frequent first. It shows in the `basic` console mode too, which hides the warnings themselves:

```
The run logged 9 warnings in 7 kinds:
  3× [WARNING] esfex.bridge.adapters: Generator 'island__solar' has invest_cost 0 and no candidate technology ...
  1× [WARNING] esfex.config.loader: 2 generator(s) have ramp_up/ramp_down = 0 where they have capacity: ...
  … and 2 more kinds (see /diagnostics/warnings or `esfex summary --section warnings`)
```

The same groups are written to `/diagnostics/warnings` in the results file (see [The Run's Warnings](scripts-and-agents.md#the-runs-warnings)).

A run that does not finish its work ends instead with `Optimization failed: …` (for instance when the master problem of a `development` run finds no plan: nothing is dispatched) or, when some operational windows of a year failed to solve, with `Optimization finished with errors: operational windows of year(s) … failed to solve and have no dispatch` (the results of the other hours are saved; the failed windows' hours are NaN in the results file and the year's totals cover the other hours, see `esfex summary`). Both exit with code 1.

#### Dry-Run Output

`--dry-run` loads the configuration and checks its data files (the same checks as [`esfex validate`](#esfex-validate)) and exits, with code 1 if a data file is missing. With `--resume` it also runs the resume checks below and prints the year the run would continue from (`… can be resumed at 2031`), or exits with code 1 and the reasons. It does not start Julia and does not compute windows or subproblems. Without `-v` it prints only the closing line; add `-v` to also see the header and summary table:

```
Dry run mode - not executing optimization
```

### Resuming an Interrupted Run

A `development` run with `master_problem.planning_mode: myopic` solves one master problem per year, each starting from the fleet the earlier years built, and then dispatches the years one by one. A 25-year run of a large system takes hours; when it is killed, crashes, loses its solver licence or the machine reboots, `--resume` continues it instead of starting over.

After every completed step (a master year, then a dispatched year) the run rewrites a checkpoint next to its results file: `my_system_29102026_1430.checkpoint.json` beside `my_system_29102026_1430.h5`. It holds what the next year starts from (the capacity each year built per technology and build year, the retirements, the NPV-based retirements, the fuel capacity, the master's RE trajectory state and yearly costs, the master plan once every year is planned, the fuel tank levels carried into the next year), the warnings logged so far, and a fingerprint of the case. The file is replaced in one step (written aside, then renamed), so a kill while it is written leaves the previous checkpoint. Keep it with the results file: without it the run cannot be resumed.

`esfex run -c CONFIG --resume [RESULTS.h5]`:

1. checks the run can be resumed, and otherwise exits with code 1 and the reason (with `--json`, in `errors`; the codes are listed below);
2. drops from the results file what the interrupted run had written of the year it did not finish;
3. restores the state and continues with that year (a master year, or the first dispatch year not completed), with the run's own `--years` and `--start-year` (leave them out, or give the same values), appending to the same results file. The log goes to the results file's directory; `--output` only says where to look for the newest file.

The resumed run gives the results the uninterrupted run would have given, and its `/diagnostics/warnings` counts the warnings of every invocation (the configuration's load warnings once per invocation).

| Error code | Meaning |
|------------|---------|
| `results_not_found` | No such results file, or no results file of the configuration in the output directory |
| `checkpoint_missing` | The results file has no checkpoint next to it (a run of ESFEX before 0.4, or the file was moved without it) |
| `checkpoint_unreadable` | The checkpoint cannot be read, or another ESFEX version wrote it in another format |
| `not_resumable` | The run or the configuration is not a myopic `development` run: perfect foresight and the operations modes solve the horizon in one go and keep no checkpoint |
| `run_complete` | The run already completed |
| `results_unreadable` | The results file cannot be opened (damaged by the interruption) |
| `years_mismatch` | `--years` or `--start-year` differ from the run's |
| `config_changed` | A model-relevant setting changed since the run started (all of the configuration counts except `logging` and the solver's `verbose`, `threads` and `time_limit`) |
| `data_changed` | An input file the configuration names (demand, availability, inflow, …) changed size or content |
| `version_changed` | Another ESFEX version started the run |
| `day_plan_changed` | The master's representative days came out different from the interrupted run's (the master year is not solved) |

`config_changed`, `data_changed` and `version_changed` are the differences `--force-resume` lets through: the years already solved keep the results of the case as it was, the rest use the case as it is now, which mixes two cases in one file; use it to raise a time limit that stopped the run, after moving the case, or when you know the change does not matter. Each difference is logged as a warning.

The Studio has no resume button yet: resume a run started from the Studio with the command above, giving its results file.

### Exit Codes

| Code | Meaning |
|------|---------|
| `0` | Success (or dry run completed) |
| `1` | Configuration error (or, with `--dry-run`, a missing data file), a refused `--resume`, or optimization failure: the master problem found no plan, every window of a year failed, or some windows of a year failed (partial results) |
| `2` | Usage error (missing `-c`, file not found, unknown option) |


---


## `esfex validate`

Loads the configuration exactly as `esfex run` would, without running anything.

```bash
esfex validate -c CONFIG [--json]
```

### Options

| Option | Short | Type | Default | Description |
|--------|-------|------|---------|-------------|
| `--config` | `-c` | Path | *required* | Path to the YAML configuration file |
| `--json` | | Flag | off | Print one JSON object (`esfex.validate/1`): each error with its YAML key path, code and a hint, the warnings, a description of the case. See [Using ESFEX from Scripts and Agents](scripts-and-agents.md#esfex-validate-json) |

### What Is Checked

- The file exists and is valid YAML.
- Every generator and battery under `generators:` / `batteries:` has all required fields (for example `min_power` and `fuel_cost` for a generator, `capacity` and `MaxChargePower` for a battery; see the [Configuration Guide](configuration.md)).
- Pydantic types, ranges and allowed values (e.g. `solver.gap` between 0 and 1, `simulation_mode`, `power_flow_mode`).
- Every system listed in `meta_network.systems` is defined under `systems` and has a demand (`demand_path` or `demand_paths`); a run stops on a system without one (error code `no_demand`).
- The demand files (`demand_path`, `demand_paths`) and the `availability_file` of every generator, technology, battery and battery technology exist, resolved as the run resolves them: relative paths under the configuration's directory. A run stops on a missing one.
- Unknown or misspelled keys are listed after `Configuration is valid!`, each with its full path (for example `systems.island.generators.diesel.min_up_time`). They are ignored, so they do not make the file invalid.

What is **not** checked:

- Per-node array lengths (a `rated_power` list longer than the number of nodes is accepted).
- The contents of the data files (columns, length).
- Unknown generator `type` values. They are replaced by `Non-renewable` with a logged warning.

Julia is not started, so a successful validation says nothing about the Julia backend or the installed solvers. Use [`esfex info`](#esfex-info) and [`esfex list-solvers`](#esfex-list-solvers) for that.

### Example: Successful Validation

```bash
esfex validate -c island_system.yaml
```

```
Validating: island_system.yaml
Configuration is valid!
        Configuration Summary
┏━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┓
┃ Setting             ┃ Value       ┃
┡━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━┩
│ Simulation Mode     │ development │
│ Solver              │ highs       │
│ Systems             │ island      │
│   island nodes      │ 3           │
│   island generators │ 5           │
│   island batteries  │ 2           │
│ Rolling Horizon     │ True        │
│ Primary Energy      │ False       │
│ N-1 Security        │ False       │
└─────────────────────┴─────────────┘
```

The generator and battery counts include existing units only, not investment candidates from `technologies` / `battery_technologies`.

### Example: Failed Validation

A generator without `min_power`:

```
Validating: broken_config.yaml
Validation failed:
Failed to load configuration: systems.island.generators.diesel.min_power: Required key 'min_power' is missing
```

An out-of-range value:

```
Validating: broken_config.yaml
Validation failed:
Configuration validation failed at solver:
1 validation error for SolverConfig
gap
  Input should be less than or equal to 1
```

A data file that is not there:

```
Validating: broken_config.yaml
Validation failed: 1 data file(s) the run reads cannot be found:
  systems.island.generators.solar.availability_file: File not found: profiles/solar.csv
  (Relative paths resolve against the configuration's directory (cases); correct the path or copy the file there.)
```

Exits with code `1` on failure, suitable for CI pipelines.


---


## `esfex export`

Converts an HDF5 results file to CSV, Excel or JSON.

```bash
esfex export -r RESULTS [OPTIONS]
```

### Options

| Option | Short | Type | Default | Description |
|--------|-------|------|---------|-------------|
| `--results` | `-r` | Path | *required* | Path to the HDF5 results file |
| `--format` | `-f` | String | `csv` | `csv`, `excel` or `json` |
| `--output` | `-o` | Path | `<results_dir>/export/` | Output **directory** (created if missing) |

`-o` is always treated as a directory. Excel and JSON exports are written into it as `<results_stem>.xlsx` / `<results_stem>.json`.

### Examples

```bash
# CSV export into results/export/
esfex export -r results/my_system_29102026_1430.h5

# CSV export into a custom directory
esfex export -r results/my_system_29102026_1430.h5 -o results/csv/

# Excel workbook: results/report/my_system_29102026_1430.xlsx
esfex export -r results/my_system_29102026_1430.h5 -f excel -o results/report/

# JSON: results/export/my_system_29102026_1430.json
esfex export -r results/my_system_29102026_1430.h5 -f json
```

### CSV Export Structure

One CSV file per HDF5 dataset, from three groups of the results file:

```
results/export/
├── summary/                        # from summary_results/
│   ├── year.csv
│   ├── total_cost.csv
│   ├── renewable_penetration.csv
│   ├── co2_emissions.csv
│   ├── loss_of_load.csv
│   └── ...
├── year_2025_threshold_0/          # one directory per simulated year
│   ├── generation/
│   │   ├── Diesel.csv
│   │   └── ...
│   ├── battery_soc/
│   │   └── ...
│   ├── curtailment.csv
│   ├── nodal_electricity_prices.csv
│   └── ...
├── year_2026_threshold_0/
└── demand/                         # from demand/
```

Other groups (for example `mga/` or `system_configuration/`) are not exported; read them directly with `h5py`.

### Excel Export

One workbook with a `Summary` sheet (the `summary_results` datasets, one column each) and a `Generation` sheet for the **first** simulated year only.

### JSON Export

The file attributes (`metadata`), the `summary_results` datasets (`summary`), and the attributes of each year group (`scenarios`). Hourly time series are not included; use CSV or read the HDF5 file directly.


---


## `esfex summary`

Summarises a results file without opening it in the Studio: per year the cost and its components (with a check that they add up to the total), the RE share against the target, load shedding, curtailment, emissions, what the master built and retired, capacity in service, storage, transmission losses and the AC power flow verification of the dispatch, when the run made one; then the run's warnings and the master's binding constraints when the file records them.

```bash
esfex summary RESULTS.h5 [--year Y ...] [--section S,...] [--json]
```

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `RESULTS` | Path | *required* | HDF5 file written by `esfex run` |
| `--year` | Integer, repeatable | all years | Only these years |
| `--section` | String, repeatable or comma-separated | all | `costs`, `re`, `shedding`, `curtailment`, `emissions`, `builds`, `capacity`, `storage`, `losses`, `ac_power_flow`, `warnings`, `binding` |
| `--json` | Flag | off | One JSON object (`esfex.summary/1`); see [Using ESFEX from Scripts and Agents](scripts-and-agents.md#esfex-summary-json) for the fields |

It reads attributes and two small datasets per year, never the generation time series, so it is quick on multi-GB files. Files written by older versions are read too; what they do not record is listed as a note. Exit code 0 when the file was read, 1 when it is not an ESFEX results file, 2 for an unknown section or a file that does not exist.

```bash
esfex summary results/island_19112026_1030.h5 --year 2030 --section costs,re
```


---


## `esfex grid`

The steps of the Studio's [Grid Builder](../workflows/grid-auto-mapping.md) without the Studio: the same code, on a project folder (the `config.yaml` the Studio's *Save* writes, with its `demand/` and `availability/` folders), with no display. Each command reads the project, changes one system and saves the project, so the Studio opens the result as it opens any project.

```bash
esfex grid fetch        -p PROJECT -s SYSTEM (--country CODE | --region FILE.geojson | --bbox S,W,N,E) [options]
esfex grid build        -p PROJECT -s SYSTEM [options]
esfex grid demand       -p PROJECT -s SYSTEM [options]
esfex grid availability -p PROJECT -s SYSTEM [--no-weather]
esfex grid export       -p PROJECT -o PROJECT.esfexp
```

`-p/--project` is the project folder or its `config.yaml`; `-s/--system` the system. Every command takes `--json` (one JSON object, schema `esfex.grid-<command>/1`; see [Using ESFEX from Scripts and Agents](scripts-and-agents.md#building-a-system-esfex-grid)). Exit code 0 when the step ran, 1 when it could not (the message says what to do), 2 for a usage error.

### `esfex grid fetch`

Downloads the grid of a region from the sources of the Studio's fetch step and keeps it in the project (`grid/<system>_features.json`), with the region (a domain GeoAsset, as the Studio keeps one). It creates the project and the system when they do not exist. A source that fails does not stop the others; it is reported.

| Option | Default | Description |
|--------|---------|-------------|
| `--country` | | A country or territory by ISO code (`JM`, `JAM`) or English name, from Natural Earth's 1:10m countries (public domain; downloaded once under the ESFEX data folder). It is fetched [with its waters](../workflows/grid-auto-mapping.md#step-1-region-fetch): the plants and substations on the shore and at sea |
| `--region` | | A GeoJSON file; its polygons are dissolved into one boundary, as for a GeoAsset |
| `--bbox` | | A box `S,W,N,E` |
| `--sources` | all | Comma-separated: `osm`, `wri`, `gem` |
| `--min-kv` | 30 | Minimum voltage (kV). The report lists what it leaves out per level (`voltage_levels`), and the levels left out that weigh at least a tenth of those kept (`floor_notices`) |
| `--min-mw` | 0.3 MW per kV of `--min-kv` | Minimum generator capacity (MW) |
| `--fuel-infrastructure` | off | Also fetch fuel entry points and fuel storage |

One of `--country`, `--region` and `--bbox` is required.

### `esfex grid build`

Places the nodes and builds the network from the fetched grid, as the build step does with automatic nodes; with availability profiles unless `--no-availability`. A system that already has a network is built again only with `--replace`, which starts it from an empty system.

| Option | Default | Description |
|--------|---------|-------------|
| `--min-nodes`, `--max-nodes` | 2, 20 | Range of the number of nodes |
| `--criteria` | `infrastructure` | Comma-separated node criteria: `infrastructure`, `demand`, `regional` |
| `--station-radius` | 1.0 | Station merge radius (km) |
| `--simplify` | 0 | Simplification level, 0 to 2 |
| `--min-component` | 2 | Drop isolated components with fewer buses |
| `--no-availability` | off | Do not write availability profiles |
| `--replace` | off | Build a system that already has a network again |

### `esfex grid demand`

Forecasts each node's demand, splits it among the node's buses by spatial demand and applies it, as the demand step does: the World Bank indicators and the ERA5 temperature are downloaded, the node files go to `demand/` on the model clock. The country is the one the nodes lie in; give `--country` when the region spans several.

| Option | Default | Description |
|--------|---------|-------------|
| `--country` | detected | ISO code |
| `--base-year` | 2025 | First year of the forecast |
| `--horizon` | 25 | Years forecast |
| `--national-gwh` | 0 (estimated) | National energy of the base year (GWh) |
| `--elasticity` | 0.80 | Demand-GDP elasticity |
| `--efficiency` | 0.005 | Efficiency gain per year |
| `--engine` | `auto` | `auto`, `xgboost` or `archetype` |
| `--ssp` | `SSP2` | GDP scenario, `SSP1` to `SSP5` |

### `esfex grid availability`

Writes the availability profile of every generator under `availability/`, as `build` does unless `--no-availability`: weather-based for wind and solar, from the river's discharge for hydro, synthetic for the rest. With `--no-weather` nothing is downloaded and wind, solar and hydro get a flat annual factor. See [Availability profiles](../workflows/grid-auto-mapping.md#availability-profiles).

### `esfex grid export`

Packs the project into an `.esfexp` bundle, as the Studio's *Export Project* does.

### Example

```bash
esfex grid fetch  -p malta -s Malta --country MT
esfex grid build  -p malta -s Malta --max-nodes 5
esfex grid demand -p malta -s Malta
esfex validate -c malta/config.yaml
esfex run -c malta/config.yaml -y 5
```


---


## `esfex import pypsa`

Writes a [PyPSA](https://pypsa.org) network (a `.nc` or `.h5` file, or a folder of PyPSA CSV files) as an ESFEX project, as the Studio's **File → Import from Another Tool...** does with a PyPSA network. Where PyPSA and ESFEX differ, an options file decides; see [Importing a PyPSA Network](pypsa-import.md) for the rules, the options and the report.

```bash
esfex import pypsa NETWORK --inspect [--json]
esfex import pypsa NETWORK -o PROJECT.esfexp [--options FILE] [--system NAME] [--json]
```

### Options

| Option | Description |
|---|---|
| `-o, --out` | The `.esfexp` project to write |
| `--options` | YAML or JSON file of import options (a key left out keeps its starting value) |
| `--inspect` | Write nothing: say what the network holds, which friction points concern it and its starting options |
| `-s, --system` | Name of the project's system (default: the network's name, else the file's) |
| `--json` | One JSON object (schema `esfex.import-pypsa/1`) |

Exit code 0 when the project was written (or the network inspected), 1 when it could not be (the message says why).


---


## `esfex import osemosys`

Writes the electricity part of an [OSeMOSYS](https://osemosys.org) model (a MathProg data file, a folder of otoole CSV files or an Excel workbook, read by [otoole](https://otoole.readthedocs.io)) as an ESFEX project, as the Studio's **File → Import from Another Tool...** does with an OSeMOSYS model. Where OSeMOSYS and ESFEX differ, an options file decides; see [Importing an OSeMOSYS Model](osemosys-import.md) for the rules, the options and the report.

```bash
esfex import osemosys MODEL --inspect [--otoole-config FILE] [--json]
esfex import osemosys MODEL -o PROJECT.esfexp [--options FILE] [--otoole-config FILE] [--system NAME] [--json]
```

### Options

| Option | Description |
|---|---|
| `-o, --out` | The `.esfexp` project to write |
| `--options` | YAML or JSON file of import options (a key left out keeps its starting value) |
| `--otoole-config` | otoole's parameter list of the model (default: OSeMOSYS's standard one) |
| `--inspect` | Write nothing: say what the model holds, which friction points concern it and its starting options |
| `-s, --system` | Name of the project's system when all regions are one system |
| `--json` | One JSON object (schema `esfex.import-osemosys/1`) |

Exit code 0 when the project was written (or the model inspected), 1 when it could not be (the message says why). The project holds every year it imported: run it with `--years` set to that number (the report's `run` gives the command).


---


## `esfex mcp`

Serves ESFEX to an AI agent over the [Model Context Protocol](https://modelcontextprotocol.io) on stdin/stdout: the MCP client (Claude Code, Claude Desktop, an IDE) starts it and calls its tools, the `--json` commands. Runs and the Grid Builder's long steps are jobs. Needs `pip install "esfex[mcp]"`; see [The MCP Server](scripts-and-agents.md#the-mcp-server-esfex-mcp).

```bash
esfex mcp [--root DIR ...]
```

| Option | Description |
|---|---|
| `--root` | A folder the server may read and write (repeatable). Default: the folder it starts in. Relative paths start at the first, where the jobs are kept (`.esfex-mcp/jobs/`) |

Without the `mcp` package it prints how to install it and exits with code 1.


---


## `esfex studio`

Opens the GIS-based Studio (PySide6 with a Leaflet.js / OpenStreetMap map) for building and editing configurations.

```bash
esfex studio [OPTIONS]
```

PySide6 is a core dependency, so no extra installation is needed.

### Options

| Option | Short | Type | Default | Description |
|--------|-------|------|---------|-------------|
| `--config` | `-c` | Path | none | Existing YAML configuration to open |
| `--output` | `-o` | Path | the `-c` file | File that File → Save writes to |

!!! note
    The configuration is saved from inside the Studio. File → Save writes to the `-o` file, or to the `-c` file when `-o` is not given; File → Save As picks another file. Relative data paths in the `-c` file are resolved against its folder; when the `-o` file is in another folder they are rewritten so the saved file still finds the data (relative to the `-o` folder when the data lies under it, absolute otherwise). Saving is disabled until the `-c` file has finished loading, and autosave never writes to the `-c` or `-o` file (it writes `~/.cache/esfex/autosave.yaml`).

### Examples

```bash
# Start from an empty map
esfex studio

# Open an existing configuration
esfex studio -c island_system.yaml

# Edit a copy: File → Save writes island_v2.yaml, not the original
esfex studio -c island_system.yaml -o island_v2.yaml
```

### Console Output

```
ESFEX - Studio
Loading: island_system.yaml
```

When the window closes, the CLI prints `Configuration saved.` if the configuration was saved during the session, or `Studio closed without saving.` otherwise. If the last save was a "Save anyway" on a configuration with errors, the file is written but does not load: the CLI prints `Configuration saved to <file>, but it does not validate:` with the error, and exits with code 1. (From Python, `launch_studio()` raises `esfex.config.loader.SavedConfigInvalidError`, with the file in `path` and the loader's error in `error`.)

See the [GUI Editor](../gui/overview.md) pages for what the Studio can do.


---


## `esfex precompile`

Compiles the ESFEX Julia package ahead of the first run. Julia compiles ESFEX's optimization code the first time a run loads it, and again after ESFEX is updated; the runs after that load the compiled package from the Julia depot. This command does that compilation now, so that the next run starts without it. A run does not need the command: without it, the first run compiles.

```bash
esfex precompile [--force]
```

| Option | Short | Description |
|--------|-------|-------------|
| `--force` | `-f` | Compile again what is compiled already |

- Two copies are compiled, each only when it is missing or out of date: the one the runs load, and the one the worker processes of Benders by day load.
- It runs in the Julia that `juliacall` uses, so no `julia` executable is needed on `PATH`.
- Where Gurobi is installed, ESFEX's code for it is compiled too.
- With everything compiled it ends in a few seconds.
- The package is compiled again when one of its `.jl` files changes. See [Compiled package](../api/bridge-julia-setup.md#compiled-package) for what is compiled and the times measured.


Exits with code `1` if the package does not compile; the message names the failing file and line.


---


## `esfex info`

Shows the ESFEX and Python versions, whether `juliacall` can be imported, and a quick check of three solvers.

```bash
esfex info [--json] [--probe/--no-probe]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--json` | off | One JSON object (`esfex.info/1`): versions, Julia, every solver with `installed` and `licensed`, data assets, paths. See [Using ESFEX from Scripts and Agents](scripts-and-agents.md#esfex-info-json) |
| `--probe/--no-probe` | on for the text output, off with `--json` | Start Julia and load the solvers. Without it the solvers are found from the Julia project files and the Gurobi and Xpress licences from where their licence file is, which takes a fraction of a second; the licence files are never read |

### Example Output

```
ESFEX version 0.5.0
Python: 3.12.4 | packaged by conda-forge | (main, Jun 17 2024, 10:23:07) [GCC 12.3.0]
Julia: Available via juliacall

Available solvers (Julia/JuMP):
  HiGHS: Available (v1.23.0)
  Gurobi: Not found
  CPLEX: Not found
```

`info` starts Julia and loads the ESFEX module to check HiGHS, Gurobi and CPLEX, so on a fresh installation it also triggers the first-time Julia setup and compilation. For the complete list of solvers, use [`esfex list-solvers`](#esfex-list-solvers).

If `juliacall` cannot be imported:

```
Julia: Not available (juliacall not installed)
...
Available solvers (Julia/JuMP):
  Julia not available - cannot check solvers
```


---


## `esfex add-solver`

Installs an optional solver into ESFEX's Julia environment.

```bash
esfex add-solver NAME
```

`NAME` is one of `gurobi`, `cplex`, `cbc`, `scip`, `xpress`. HiGHS, GLPK, Ipopt, Clarabel and SCS ship with ESFEX and need no installation.

The solver's Julia package is added to a dedicated environment, `<depot>/environments/esfex_solvers`, where `<depot>` is the first entry of `JULIA_DEPOT_PATH` or `~/.julia`. ESFEX puts this environment on Julia's `LOAD_PATH` at startup, so the solver is found on the next run and survives ESFEX upgrades. After installing, the command imports the package once, so build or licence problems are reported here rather than during a solve.

Gurobi and CPLEX need the vendor software and a licence to be discoverable while the Julia package builds (for Gurobi, e.g. `GUROBI_HOME` and `GRB_LICENSE_FILE`). CBC and SCIP need no licence.

```bash
esfex add-solver gurobi
```

```
Gurobi.jl installed and verified. Select 'gurobi' as the solver in Studio or your config.
```

Exit codes: `0` on success, `1` if the install or the verification import fails, `2` for an unknown solver name.

!!! note
    Install solvers with `esfex add-solver` rather than `Pkg.add` in a Julia session. A plain `Pkg.add` goes into whatever environment is active in that session, which is usually not one ESFEX loads.


---


## `esfex remove-solver`

Removes a solver previously installed with `esfex add-solver`.

```bash
esfex remove-solver NAME
```

`NAME` is one of `gurobi`, `cplex`, `cbc`, `scip`, `xpress`. Exit codes as for `add-solver`.


---


## `esfex list-solvers`

Shows every solver ESFEX knows and whether it is available.

```bash
esfex list-solvers
```

```
    ESFEX solvers
┏━━━━━━━━━━┳━━━━━━━━━━━┳━━━━━━━━━━┓
┃ Solver   ┃ Available ┃ Type     ┃
┡━━━━━━━━━━╇━━━━━━━━━━━╇━━━━━━━━━━┩
│ cbc      │ no        │ optional │
│ clarabel │ yes       │ bundled  │
│ cplex    │ no        │ optional │
│ glpk     │ yes       │ bundled  │
│ gurobi   │ yes       │ optional │
│ highs    │ yes       │ bundled  │
│ ipopt    │ yes       │ bundled  │
│ scip     │ no        │ optional │
│ scs      │ yes       │ bundled  │
│ xpress   │ no        │ optional │
└──────────┴───────────┴──────────┘

Install a commercial solver with: esfex add-solver cplex
```

Availability is read from the `[deps]` of two Julia `Project.toml` files: ESFEX's own (the bundled solvers) and the `esfex_solvers` environment (solvers added with `add-solver`). Julia is not started, so the check is fast, but it shows what is installed, not whether a licence is valid. Python packages such as `gurobipy` play no part in it.


---


## `esfex plugin`

Plugins are directories containing a manifest and Python code; no pip or PyPI integration is involved. The CLI discovers them in:

1. `~/.esfex/plugins/` (user level; `install` puts plugins here)
2. Each directory listed in `ESFEX_PLUGIN_PATH` (separated by `:` on Linux/macOS, `;` on Windows)

A project's own `<project>/.esfex/plugins/` directory is **not** scanned by default: opening someone else's project would otherwise run code it ships. Project-level plugins are loaded only when a caller of the Python API passes `include_project_dir=True` to the plugin manager; the CLI and runner never do. See [Plugin Development](../contributing/plugin-development.md).

### Sub-commands

| Sub-command | Description |
|-------------|-------------|
| `esfex plugin list` | List discovered plugins and their status |
| `esfex plugin install` | Install a plugin from git or a ZIP file |
| `esfex plugin trust NAME` | Trust a plugin's current files so it loads (see [Trusted Plugins](../gui/plugins.md#trusted-plugins)) |
| `esfex plugin uninstall NAME` | Remove a plugin directory |
| `esfex plugin enable NAME` | Enable a disabled plugin |
| `esfex plugin disable NAME` | Disable a plugin without uninstalling it |

### `esfex plugin list`

```bash
esfex plugin list
```

Example output:

```
                         ESFEX Plugins
┏━━━━━━━━━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Name             ┃ Version ┃ Category ┃ Status   ┃ Description                  ┃
┡━━━━━━━━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ availability_gen │ 0.1.0   │ data     │ enabled  │ Generate availability CSVs   │
│ weather_forecast │ 0.2.1   │ data     │ disabled │ Weather-based demand forecast│
└──────────────────┴─────────┴──────────┴──────────┴─────────────────────────────┘
```

A plugin that would be skipped by the trusted list shows `untrusted` after its status; approve it with `esfex plugin trust NAME`. If no plugins are found, the command prints `No plugins found.` followed by the search locations (`~/.esfex/plugins/` and `$ESFEX_PLUGIN_PATH`).

### `esfex plugin install`

| Option | Short | Type | Description |
|--------|-------|------|-------------|
| `--git` | | String | Git URL to clone (`https://` or `git://`) |
| `--zip` | | Path | ZIP file to extract |
| `--name` | `-n` | String | Target directory name (git installs) |
| `--trust-host` | | Flag | Allow a git host outside the default list (see below) |

```bash
# Install from GitHub
esfex plugin install --git https://github.com/user/esfex-weather

# Install from GitHub with a custom directory name
esfex plugin install --git https://github.com/user/esfex-weather --name weather_plugin

# Install from another git host you trust
esfex plugin install --git https://git.example.org/team/esfex-weather.git --trust-host

# Install from a ZIP file
esfex plugin install --zip weather_plugin.zip
```

Git installs from github.com, gitlab.com, bitbucket.org, codeberg.org and git.sr.ht work as they are. Any other host is refused unless you add `--trust-host`, the command-line equivalent of the confirmation the Studio asks for. The plugin's code runs with your permissions, so use it only for a source you trust.

Output on success:

```
Installed plugin: weather_forecast
```

### `esfex plugin uninstall`

```bash
esfex plugin uninstall weather_forecast
```

```
Uninstalled plugin: weather_forecast
```

### `esfex plugin enable` / `disable`

Disabled plugins are not loaded during runs or in the Studio. The setting persists across sessions.

```bash
esfex plugin disable weather_forecast
esfex plugin enable weather_forecast
```

```
Disabled plugin: weather_forecast
Enabled plugin: weather_forecast
```

### Plugin commands

Plugins can add their own commands, run as `esfex <plugin name> <command> ...` (for example `esfex carbon_tracker report results.h5`); `esfex --help` lists them. To provide them, `esfex` loads the enabled, trusted plugins when it starts with a command that is not built in, or with `--help`. Built-in commands do not load plugins at startup. A plugin that fails to load, or whose name is already an `esfex` command, is skipped with a message and the other commands keep working.


---


## `esfex train-demand-model`

Trains the XGBoost hourly demand-shape model (the only demand engine) on the dataset written by [`esfex build-demand-dataset`](#esfex-build-demand-dataset): the hourly demand and ERA5 temperature of each series, plus the pixel features (GDP per capita, population density, urbanization) sampled at the series' location. The model is validated by temporal cross-validation (folds by year) and saved. The command downloads no demand data; raster tiles of the pixel features missing locally are fetched on first use.

```bash
esfex train-demand-model [OPTIONS]
```

| Option | Short | Type | Default | Description |
|--------|-------|------|---------|-------------|
| `--output` | `-o` | Path | `demand_model.xgb` in `$ESFEX_DATA_ROOT/data/models` | Where to write the trained model |
| `--cache-dir` | | Path | `$ESFEX_DATA_ROOT/data/demand_dataset` | Dataset directory (the `--cache-dir` of `build-demand-dataset`) |
| `--folds` | | Integer | `3` | Temporal cross-validation folds |

A model saved at the default path replaces the one shipped with ESFEX in the Studio's Demand Estimation workflow. The XGBoost model's country encoding (ISO3 → `country_id`) is saved next to the model as `demand_xgb_country_map.json` (the shipped model has its own); the dataset directory keeps its own copy. The forecast uses the encoding next to the model it loads, so a model without one cannot be used. At inference the model gets the features of its training rows, built by the same code (see [Demand Distribution](../workflows/demand-distribution.md)). A model trained to another `--output` leaves the files in `$ESFEX_DATA_ROOT/data/models` untouched. The demand density model that the Grid Builder and the Demand Forecast workflow use is not trained by this command: it is the model of a published article, fitted by the article's own pipeline (see [Demand Density Model](../contributing/demand-density-model.md)).


---


## `esfex build-demand-dataset`

Downloads hourly electricity demand from public sources plus ERA5 hourly temperature, and writes standardized Parquet files. The first run downloads 5–50 GB depending on the sources (cached).

Each Parquet file holds one year of 8760 hours (29 February dropped) on the local civil time of the series' location, with daylight saving time where its time zone has it: `timestamp` is the local hour (time-zone aware), `demand_mw` the demand and `temperature_c` the ERA5 temperature of the same instant. The sources deliver demand on different clocks (UTC, a fixed offset or local time) and ERA5 comes in UTC; both are converted when the files are written. The demand models are trained on these local hours, the convention their forecasts use. A dataset built by an earlier version mixes clocks: build it again before training (the ERA5 downloads are cached under new names, `era5_utc_*.npy`, so they are fetched again).

```bash
esfex build-demand-dataset [OPTIONS]
```

| Option | Short | Type | Default | Description |
|--------|-------|------|---------|-------------|
| `--sources` | `-s` | String | `all` | Comma-separated: `all`, or any of `opsd`, `entsoe`, `brazil`, `colombia`, `japan`, `rte`, `uk`, `eskom`, `australia`, `usa`, `turkey`, `chile`, `argentina`, `mexico`, `korea`, `taiwan`, `peru`. Only the named sources are fetched; an unknown name is an error |
| `--cache-dir` | | Path | | Output directory for the dataset |


---


## Environment Variables

| Variable | Description |
|----------|-------------|
| `ESFEX_PLUGIN_PATH` | Extra plugin directories (`:`-separated on Linux/macOS, `;` on Windows) |
| `JULIA_DEPOT_PATH` | Julia depot; its first entry also decides where the `esfex_solvers` environment lives |
| `ESFEX_JULIA_RESOLVE` | Set to `1` to let ESFEX re-resolve its Julia project when `Pkg.instantiate()` cannot install missing packages (off by default; see [Julia Package Errors](../getting-started/installation.md#julia-package-errors)) |
| `JULIA_NUM_THREADS` | Julia threads; ESFEX sets it to `4` if unset. ESFEX's Julia code is not threaded; solver threads come from `solver.threads` |
| `ESFEX_DATA_ROOT` | Dataset and cache root (Geofabrik extracts, OSM tiles, the GEM plant database, CMIP6 subsets, the GDP rasters of the demand forecast, the population and GDP rasters of `train-demand-model`); default `~/.esfex/data` |
| `ESFEX_ASSETS_URL` | Where the demand forecast and `train-demand-model` download their population and GDP rasters; default the ESFEX data release on GitHub. Any URL Python's `urllib` opens, `file://` included |
| `GUROBI_HOME`, `GRB_LICENSE_FILE` | Gurobi installation and licence, needed when running `esfex add-solver gurobi` and when solving |
| `CPLEX_STUDIO_BINARIES` | CPLEX installation, needed when running `esfex add-solver cplex` |

Shell completion (`--install-completion`) is disabled in the `esfex` CLI.
