<p align="center">
  <img src="docs/assets/esfex.png" alt="ESFEX Logo" width="460"/>
</p>

<h1 align="center">ESFEX — Energy System Flexibility Studio</h1>

<p align="center">
  <strong>A framework for power system capacity expansion and operational dispatch under high renewable penetration</strong>
</p>

<p align="center">
  <a href="https://github.com/Net-Zero-Horizon/ESFEX/actions/workflows/ci.yml">
    <img src="https://github.com/Net-Zero-Horizon/ESFEX/actions/workflows/ci.yml/badge.svg" alt="CI">
  </a>
  <a href="https://codecov.io/gh/Net-Zero-Horizon/ESFEX">
    <img src="https://codecov.io/gh/Net-Zero-Horizon/ESFEX/branch/main/graph/badge.svg?flag=python" alt="codecov (python)">
  </a>
  <a href="https://esfex.readthedocs.io/">
    <img src="https://readthedocs.org/projects/esfex/badge/?version=latest" alt="Documentation">
  </a>
  <a href="https://doi.org/10.1016/j.softx.2026.103244">
    <img src="https://img.shields.io/badge/SoftwareX-10.1016%2Fj.softx.2026.103244-blue.svg" alt="Article">
  </a>
  <a href="https://doi.org/10.5281/zenodo.20504838">
    <img src="https://zenodo.org/badge/DOI/10.5281/zenodo.20504838.svg" alt="DOI">
  </a>
  <a href="https://pypi.org/project/esfex/">
    <img src="https://img.shields.io/pypi/pyversions/esfex.svg" alt="Python versions">
  </a>
  <a href="https://julialang.org/">
    <img src="https://img.shields.io/badge/Julia-1.9%2B-9558B2.svg" alt="Julia">
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg" alt="License">
  </a>
  <a href="https://api.reuse.software/info/github.com/Net-Zero-Horizon/ESFEX">
    <img src="https://api.reuse.software/badge/github.com/Net-Zero-Horizon/ESFEX" alt="REUSE status">
  </a>
  <a href="https://www.bestpractices.dev/projects/13101">
    <img src="https://www.bestpractices.dev/projects/13101/badge" alt="OpenSSF Best Practices">
  </a>
  <a href="https://github.com/astral-sh/ruff">
    <img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff">
  </a>
  <a href="https://pypi.org/project/esfex/">
    <img src="https://img.shields.io/pypi/v/esfex.svg" alt="PyPI">
  </a>
  <a href="https://pepy.tech/project/esfex">
    <img src="https://static.pepy.tech/badge/esfex" alt="Downloads">
  </a>
  <img src="https://img.shields.io/badge/status-beta-yellow.svg" alt="Status">
</p>

<p align="center">
  <a href="#overview">Overview</a> •
  <a href="#key-features">Features</a> •
  <a href="#installation">Installation</a> •
  <a href="#quick-start">Quick Start</a> •
  <a href="#the-studio">Studio</a> •
  <a href="#documentation">Documentation</a> •
  <a href="#citation">Citation</a>
</p>

---

## Overview

**ESFEX** (Energy System Flexibility) is an open-source power system planning framework that co-optimizes generation, storage, and transmission investment over multi-decade horizons while explicitly capturing the operational flexibility constraints that arise in systems with high shares of variable renewable energy.

It couples a strategic **capacity expansion planner** (Master Problem) with a detailed **operational dispatch engine** through a two-stage decomposition — bridging the gap between long-term investment planning tools and short-term production cost models. The master problem already includes operational constraints (ramp rates, minimum stable generation, storage cycling, demand response, sector coupling) on representative days, and every year of the resulting plan is then dispatched hour by hour, so operating problems such as unserved demand or excess curtailment show up in the results.

ESFEX is implemented as a hybrid system: **Python** handles configuration, data management, orchestration, the GIS Studio, and post-processing; **Julia** (via [JuMP](https://jump.dev/)) handles the mathematical optimization, leveraging its compiled performance for large-scale LP and MIP problems. The two communicate through [`juliacall`](https://github.com/JuliaPy/PythonCall.jl). The architecture is modular: seven interlinked optimization models can be selectively enabled depending on the study scope.

### Target Applications

- **Island power systems and isolated grids** transitioning from diesel dependence to high RE penetration
- **Regional transmission planning** with DC and AC power flows, N-1 security, and transmission investment
- **Sector coupling studies** combining electricity, hydrogen (electrolyzer), fuel logistics (primary energy), and electric vehicles (V2G)
- **Policy analysis** evaluating RE targets, CO₂ budgets, storage mandates, and technology cost trajectories
- **Near-optimal space exploration** via MGA (Hop-Skip-Jump) or SPORES (per-objective sweep) for robust investment strategies under uncertainty
- **Academic research** in energy systems optimization, flexibility quantification, and capacity expansion methodology

---

## Key Features

### Optimization Architecture

- **Two-stage decomposition** — Master Problem (all years simultaneously, representative days/periods, optional Benders decomposition) + Operational Dispatch (year-by-year, full chronological year).
- **Rolling horizon dispatch** — Configurable overlapping time windows with boundary-condition propagation (battery SOC, generator status) and automatic result stitching.
- **Three simulation modes** — `development` (LP master problem + LP dispatch, optionally with unit commitment), `economic_dispatch` (fixed fleet; LP, or conic/NLP with AC-OPF), `unit_commitment` (MIP, binary startup/shutdown with min up/down times).
- **Unit decommissioning planning** — Age-based retirement plus NPV-based retirement for flexible phase-out / retention of the unit inventory.

### Power System Modeling

- **DC power flow** — Bus-level KCL with angle-based line flows (`P = (S_base/x)·Δθ`, one angle reference per connected component), piecewise-linear losses, and transmission investment.
- **AC optimal power flow** — Five selectable ACOPF formulations: SOC relaxation (convex W-space), QC relaxation (McCormick envelopes), SDP relaxation, Polar NLP (exact V-θ) and Rectangular NLP (exact e-f). The relaxations use conic solvers (Clarabel, SCS, or a commercial solver for SOC/QC); the exact NLP formulations use Ipopt. Models voltage magnitudes, reactive balance, apparent-power limits (`P² + Q² ≤ S²`).
- **AC power flow verification** — Post-DC Newton-Raphson AC power flow (native Julia solver + pandapower bridge for IEC 60909 short-circuit analysis) to validate voltage profiles and detect violations the DC approximation misses.
- **N-1 security** — Automatic critical-contingency identification with post-contingency flow redistribution for generation and transmission, in both DC and AC.
- **Frequency stability** — Post-contingency ROCOF, frequency nadir, and steady-state frequency via a center-of-inertia (COI) model, with N-1 screening of online generators.
- **Battery storage** — Cyclic SOC, charge/discharge efficiency, calendar + throughput degradation, power/energy co-optimization with duration bounds.
- **Flexible demand** — Multi-sector decomposition with criticality-weighted load shedding and intra-day shifting of deferrable loads.

### Sector Coupling

ESFEX treats sector coupling as a first-class architectural principle. Any energy end-use — electrical, thermal, chemical, or kinetic — can be represented as a demand with its own temporal profile, criticality, and coupling constraints, so arbitrary power-to-X / X-to-power pathways can be modeled without touching the core formulation.

- **Electrolyzer (P2H₂)** — Power-to-hydrogen with capacity investment, load-dependent efficiency, ramp constraints, and coupling to both the electrical balance and hydrogen demand.
- **Primary energy supply chain** — Multi-fuel import nodes, storage tanks, and transport links (pipelines/tankers) coupled to generator fuel consumption.
- **Electric vehicles** — Multi-method fleet adoption, multi-category vehicles (passenger, bus, truck…), time-of-day charging, and bidirectional V2G optimization, via [evrex](https://github.com/Net-Zero-Horizon/evrex).
- **Rooftop solar** — Stochastic adoption with behind-the-meter generation modeled as negative demand, via [rooftex](https://github.com/Net-Zero-Horizon/rooftex).
- **Flexible sectoral demand** — Sector-specific criticality and temporal flexibility for demand-side participation in system balancing.

### Planning and Analysis

- **MGA and SPORES** — Near-optimal alternatives under a shared cost-slack envelope: classical Hop-Skip-Jump diversity (MGA) and per-objective sweeps (SPORES: minimum build, technology equity, regional equity, evolutionary distance).
- **Stochastic programming** — Scenario-based expansion with probability-weighted costs and shared investment variables (EVPI/VSS analysis).
- **Sobol sensitivity analysis** — Global sensitivity indices quantifying how input uncertainty (costs, demand growth, availability) propagates to investment decisions and system cost.
- **Progressive RE targets** — Linear interpolation from initial to target RE penetration with annual increment bounds and constraint-based curtailment limits.

### Tools and Interface

- **GIS-based Studio** — A PySide6 + Leaflet.js map for visually building power systems: place nodes, generators, batteries, and transmission lines with polyline routing. Includes resource-assessment wizards for rooftop solar, utility-scale PV ([solarex](https://github.com/Net-Zero-Horizon/solarex)), wind ([windrex](https://github.com/Net-Zero-Horizon/windrex)), and OTEC ([OTEX](https://github.com/Net-Zero-Horizon/OTEX)) availability profiles.
- **Plugin system** — Directory-based plugins with simulation lifecycle hooks, GUI integration, and Julia overlay modules for custom constraints.
- **CLI** — `run`, `validate`, `export`, `studio`, `precompile`, `info`, `add-solver` / `remove-solver` / `list-solvers` and `plugin` commands (plus `train-demand-model` / `build-demand-dataset` demand-data utilities) with Rich formatting and progress tracking.
- **HDF5 output** — Structured results with derived metrics (LCOE, VALLCOE, capacity factor) exportable to CSV, Excel, and JSON.

---

## Feature Comparison

| Feature | ESFEX | PyPSA | GenX | Calliope | TIMES | OSeMOSYS |
|---------|:-----:|:-----:|:----:|:--------:|:-----:|:--------:|
| Capacity expansion | ● | ● | ● | ● | ● | ● |
| Operational dispatch (hourly) | ● | ● | ● | ● | Time slices | Time slices |
| Two-stage decomposition | ● | ○ | ○ | ○ | ○ | ○ |
| Rolling horizon dispatch | ● | ● | ○ | ● | ○ | ○ |
| DC power flow (KCL/KVL) | ● | ● | ○ | ○ | ○ | ○ |
| AC optimal power flow | ● | ◐* | ○ | ○ | ○ | ○ |
| Battery cyclic SOC | ● | ● | ● | ● | Simplified | Simplified |
| EV fleet modeling (V2G) | ● | Limited | ○ | ○ | ● | ○ |
| Primary energy supply chain | ● | Limited | ○ | Limited | ● | Partial |
| Electrolyzer / P2H₂ | ● | ● | ● | ● | ● | Limited |
| Stochastic programming | ● | ● | ○ | ○ | ● | ○ |
| N-1 security constraints | ● | ● | ○ | ○ | ○ | ○ |
| MGA / near-optimal | MGA + SPORES | MGA | MGA | SPORES | ○ | ○ |
| Sobol sensitivity | ● | ○ | ○ | ○ | ○ | ○ |
| GIS-based Studio | ● | ○ | ○ | ○ | ○ | ○ |
| Plugin / extension system | ● | ○ | ○ | ○ | ○ | ○ |
| Solver backend | JuMP | Linopy | JuMP | Pyomo | GAMS | GLPK/CBC |

<sub>● full support · ◐ partial · ○ not supported. *PyPSA performs an AC power flow via Newton-Raphson, not a full ACOPF. See [`docs/index.md`](docs/index.md) for the extended comparison and citations.</sub>

---

## Installation

ESFEX is a hybrid Python/Julia package. It needs Python 3.10–3.13. Julia (≥ 1.9) is managed through `juliacall`: a suitable Julia on your `PATH` is used, otherwise one is downloaded on first use, and ESFEX's Julia dependencies are installed automatically.

> **Windows note:** install Python from [python.org](https://www.python.org/downloads/windows/) or Anaconda/Miniconda — **not** from the Microsoft Store. The Store build runs in a sandbox with a redirected filesystem that breaks native DLL loading (PySide6/Qt) and per-user `pip` paths.

### From PyPI

```bash
pip install esfex
```

### Conda / Mamba

Create an environment where conda-forge supplies the native dependencies (Qt,
the Julia bridge, HDF5, BLAS) and ESFEX is installed from PyPI on top:

```bash
conda env create -f environment.yml   # or: mamba env create -f environment.yml
conda activate esfex
esfex info
```

`environment.yml` allows the same Python versions as pip (3.10–3.13).

### From source (development mode)

```bash
git clone https://github.com/Net-Zero-Horizon/ESFEX.git
cd ESFEX
pip install -e .
```

The GIS Studio (PySide6) is included in the core install — no extra is required.

### Windows: if `esfex` is "not recognized"

`esfex` is a console script that pip installs into your environment's
`Scripts\` folder. **pip does not modify `PATH`** — if that folder is not
already on `PATH`, the `esfex` command will not be found (pip prints a yellow
*"installed in '…\Scripts' which is not on PATH"* warning). This is common on
Windows when Python was installed without **"Add Python to PATH"**, when the
install fell back to a per-user location (`%AppData%\Roaming\Python\…\Scripts`),
or with the Microsoft Store build of Python.

The robust, `PATH`-independent way to launch ESFEX is to run it as a module —
this only needs `python` itself on `PATH`:

```bash
python -m esfex studio          # equivalent to: esfex studio
python -m esfex run -c my_system.yaml
```

Alternatively, install into a virtual environment and **activate it** (then
`Scripts\` is on `PATH` for that shell), and remember that `PATH` changes are
only picked up by **newly opened** terminals:

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install esfex
esfex studio
```

### Optional dependency groups

All runtime features — visualization, sensitivity analysis, resource
workflows, benchmarking, and the ML/DL demand models — ship as **core
dependencies**, so a plain `pip install esfex` already includes them.
The only optional group is the developer tooling:

```bash
pip install -e ".[dev]"          # pytest, pytest-cov, pytest-xdist, ruff, black, mypy
```

### Julia backend

The Julia optimization models live in [`src/esfex/julia/`](src/esfex/julia/) with their own `Project.toml`. The first time Julia is needed (`esfex run`, or `esfex info` to do it up front), the Julia packages are installed and compiled automatically. To build a sysimage for faster startup:

```bash
esfex precompile
```

`precompile` runs `julia` as a separate process, so it needs a `julia` executable on `PATH`.

### Solvers

ESFEX supports ten solver backends, selectable per run (`--solver`) or in the config: **HiGHS** (default), CBC, GLPK, Gurobi, CPLEX, SCIP, and Xpress for LP/MIP problems; Clarabel and SCS for conic relaxations; and Ipopt for the nonlinear ACOPF formulations.

Only the **open-source** solvers are bundled (HiGHS, GLPK, Clarabel, SCS,
Ipopt). The **commercial / optional** solvers (Gurobi, CPLEX, Xpress, CBC, SCIP)
are *not* installed by default — they require a license and/or a large build that
are the user's responsibility. This keeps the default install smaller and free of
license-locked binaries.

They remain fully selectable — install one on demand:

```bash
# with a valid license already configured (e.g. GUROBI_HOME / GRB_LICENSE_FILE)
esfex add-solver gurobi        # cbc and scip are free / no license
esfex list-solvers             # show what's available
esfex remove-solver gurobi
```

`add-solver` installs the backing Julia package into a dedicated ESFEX solver
environment that is **stacked on Julia's load path** — so it loads automatically
on the next run, **survives ESFEX upgrades**, and always targets the Julia that
ESFEX actually uses (no "installed into the wrong Julia" pitfalls). The install
verifies the solver loads, so any license/build problem is reported immediately
rather than mid-solve. Once installed, the solver appears in the Studio solver
list and is usable via `--solver <name>`.

---

## Quick Start

```bash
# Validate a configuration file
esfex validate -c my_system.yaml

# Run a 25-year capacity expansion + dispatch simulation
esfex run -c my_system.yaml --years 25 --verbose

# Run in unit-commitment (MIP) mode with a specific solver
esfex run -c my_system.yaml --mode unit_commitment --solver gurobi

# Export results to CSV (the run writes results/<config>_<ddmmyyyy>_<HHMM>.h5)
esfex export -r results/my_system_29102026_1430.h5 -f csv

# Show version and system information
esfex info
```

### Python API

```python
from pathlib import Path

from esfex import load_config
from esfex.runner import Orchestrator

config_file = Path("my_system.yaml")
config = load_config(config_file)
orchestrator = Orchestrator(config, output_dir="./results",
                            config_path=config_file)
results = orchestrator.run(years=25)

for year in results:
    print(f"Year {year.year}: RE={year.re_penetration:.1%}, "
          f"Cost=${year.objective:,.0f}")
```

---

## The Studio

<p align="center">
  <img src="docs/assets/studio-screenshot.png" alt="ESFEX Studio — GIS-based power system designer" width="900"/>
</p>

ESFEX ships with an interactive, map-based **Studio** for building and editing power-system configurations visually instead of hand-writing YAML.

```bash
esfex studio                     # start from a blank canvas
esfex studio -c my_system.yaml   # open an existing configuration
```

> On Windows, if `esfex` is "not recognized", launch it as a module instead:
> `python -m esfex studio`. See [Installation → Windows](#windows-if-esfex-is-not-recognized).

Place nodes, generators, batteries, and transmission lines directly on a Leaflet map with geographic routing, edit element parameters through validated forms, and run resource-assessment wizards (rooftop solar, utility PV via [solarex](https://github.com/Net-Zero-Horizon/solarex), wind via [windrex](https://github.com/Net-Zero-Horizon/windrex), OTEC via [OTEX](https://github.com/Net-Zero-Horizon/OTEX)) to generate availability profiles. The Studio writes standard ESFEX YAML that `esfex run` and the Python API load directly.

---

## Configuration

ESFEX is driven by a single YAML configuration describing the system topology, technologies, temporal settings, and solver options. Key top-level sections:

| Section | Purpose |
|---------|---------|
| `simulation_mode` | `development`, `economic_dispatch`, or `unit_commitment` |
| `temporal` | Resolution, rolling-horizon window/overlap, investment resolution |
| `solver` | Solver name, threads, gap, time limit, solver-specific options |
| `master_problem` | Representative days, planning mode, Benders, MGA/SPORES |
| `meta_network` | Systems to include and the links between them |
| `systems` | One entry per power system (keys below) |

Main keys of each `systems.<name>` entry:

| Key | Purpose |
|-----|---------|
| `demand_path` / `demand_paths` | Hourly demand file(s) |
| `nodes` / `buses` | Network topology and demand assignment |
| `generators` / `batteries` | Existing units (per-node lists) |
| `technologies` / `battery_technologies` | Investment candidates |
| `transmission_lines_geo`, `transformers`, `acdc_converters`, `freq_converters` | Network elements |
| `power_flow_mode`, `dc_power_flow`, `ac_power_flow` | Power-flow formulation and parameters |
| `penalties`, `co2_budget` | Soft-constraint costs and emissions budget |
| `development_zones` | Candidate sites for new generation investment |

See the [Configuration Reference](docs/reference/config-reference.md) and the [User Guide](docs/user-guide/configuration.md) for the full schema.

---

## Project Structure

```
ESFEX/
├── src/esfex/
│   ├── cli.py                  # Typer CLI entry point
│   ├── runner.py               # Orchestrator (two-stage run loop)
│   ├── config/                 # Pydantic schema + YAML loader
│   ├── bridge/                 # Python↔Julia bridge (juliacall adapters)
│   ├── julia/                  # Julia optimization models (JuMP)
│   │   └── src/ESFEX.jl        # Power system, master problem, AC/DC flow, …
│   ├── models/                 # EV, rooftop solar, demand estimation
│   ├── io/                     # Demand loading, HDF5/CSV/Excel export
│   ├── topology/               # Network construction and reduction
│   ├── sensitivity/            # Sobol / sensitivity analysis
│   ├── analysis/               # Post-processing and derived metrics
│   ├── visualization/          # PySide6 GIS Studio + result charts
│   ├── plugins/                # Plugin framework and discovery
│   └── paths.py                # Central data-path registry
├── tests/                      # Test suite (pytest)
├── docs/                       # MkDocs documentation
├── mkdocs.yml                  # Documentation site config
└── pyproject.toml              # Package + dependency configuration
```

---

## Documentation

Full documentation is built with MkDocs and lives under [`docs/`](docs/).

| Section | Description |
|---------|-------------|
| [Getting Started](docs/getting-started/installation.md) | Installation, quickstart, architecture, core concepts |
| [Tutorials](docs/tutorials/single-system.md) | Single-system, multi-node, EV, stochastic, sensitivity |
| [User Guide](docs/user-guide/cli.md) | CLI, configuration, master problem, data formats |
| [GUI Editor](docs/gui/overview.md) | Interactive map-based grid editor (Studio) |
| [Mathematical Formulation](docs/formulation/overview.md) | Master problem, dispatch, DC/AC flow, primary energy, electrolyzer |
| [API Reference](docs/api/index.md) | Python and Julia public API |
| [Reference](docs/reference/config-reference.md) | Config fields, HDF5 schema, constraint catalog, glossary |

To serve the docs locally:

```bash
pip install mkdocs-material
mkdocs serve
```

---

## Requirements

- **Python** 3.10, 3.11, 3.12 or 3.13
- **Julia** ≥ 1.9 (managed via `juliacall`)
- Core Python: NumPy, Pandas, SciPy, h5py, Pydantic, NetworkX, Typer, Rich, PySide6
- A supported solver: HiGHS (default, open-source), or Gurobi / CPLEX / CBC / GLPK / SCIP / Xpress / Clarabel / SCS / Ipopt

---

## Citation

If you use ESFEX in academic work, please cite the article:

```bibtex
@article{sotocalvo2026esfex,
  title   = {{ESFEX}: an open-source framework for multi-model power-system
             optimization and energy-flexibility analysis},
  author  = {Soto Calvo, Manuel and Lee, Han Soo},
  journal = {SoftwareX},
  volume  = {36},
  pages   = {103244},
  year    = {2026},
  doi     = {10.1016/j.softx.2026.103244}
}
```

To cite the software of a given release, use its Zenodo record:

```bibtex
@software{esfex2026,
  title   = {ESFEX: Energy System Flexibility — Power System Optimization},
  author  = {Soto Calvo, Manuel and Lee, Han Soo},
  year    = {2026},
  url     = {https://github.com/Net-Zero-Horizon/ESFEX},
  doi     = {10.5281/zenodo.20504838},
  version = {0.4.5},
  license = {Apache-2.0}
}
```

---

## Contributing

Contributions are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) for the requirements for acceptable contributions (coding standard, tests, and the pull-request process), with [Development Setup](docs/contributing/development-setup.md) for the development environment and [Testing](docs/contributing/testing.md) for the test workflow. Bug reports and feature requests go to the [GitHub issue tracker](https://github.com/Net-Zero-Horizon/ESFEX/issues).

---

## License

ESFEX is released under the **Apache License 2.0** — see [LICENSE](LICENSE) for the full text.
Third-party data shipped with ESFEX (the demand model's climate, population, land and
energy-statistics grids) and the JavaScript libraries bundled with Studio keep their own
licences; [DATA_SOURCES.md](DATA_SOURCES.md) lists them with the attributions and citations
their terms ask for, and [LICENSES/](LICENSES) holds the licence texts.
