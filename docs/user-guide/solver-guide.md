# Solver Guide

## Supported Solvers

ESFEX builds its models with JuMP [**[20]**](../reference/bibliography.md#ref20) and can hand them to ten solvers. Five ship with ESFEX; the other five are installed on demand with [`esfex add-solver`](cli.md#esfex-add-solver).

| Solver | `solver.name` | Shipped with ESFEX | Problem classes | License |
|--------|---------------|:------------------:|-----------------|---------|
| **HiGHS** [**[21]**](../reference/bibliography.md#ref21) | `highs` | Yes (default) | LP, MIP, QP | Open source (MIT) |
| **GLPK** | `glpk` | Yes | LP, MIP | Open source (GPL) |
| **Clarabel** | `clarabel` | Yes | LP, SOCP, SDP | Open source (Apache 2.0) |
| **SCS** | `scs` | Yes | LP, SOCP, SDP | Open source (MIT) |
| **Ipopt** | `ipopt` | Yes | NLP | Open source (EPL) |
| **Gurobi** | `gurobi` | `esfex add-solver gurobi` | LP, MIP, QP, SOCP | Commercial (free academic) |
| **CPLEX** | `cplex` | `esfex add-solver cplex` | LP, MIP, QP, SOCP | Commercial (free academic) |
| **Xpress** | `xpress` | `esfex add-solver xpress` | LP, MIP, QP, SOCP | Commercial (free academic) |
| **CBC** | `cbc` | `esfex add-solver cbc` | LP, MIP | Open source (EPL) |
| **SCIP** | `scip` | `esfex add-solver scip` | LP, MIP | Open source (Apache 2.0) |

### Solver Selection Guidance

- **Start with HiGHS**: free, shipped with ESFEX, and the default. It handles the LP master problem and DC-OPF dispatch well.
- **Use Gurobi, CPLEX or Xpress for large models**, especially unit commitment (MIP), if you have a licence.
- **Avoid GLPK for production**: it is much slower and numerically weaker. Use it only for small tests.
- **AC-OPF needs a matching solver**: see the compatibility table below.

### Formulation and Solver Compatibility

The operational dispatch formulation is chosen per system with `power_flow_mode`. ESFEX passes the configured solver to the dispatch unchanged; it does not switch solvers for you, so an incompatible choice makes the operational solve fail. The Studio greys out incompatible solvers once a formulation is selected. Two solves are linear in every mode: the master problem and the [mid-term schedule of the reservoirs](../formulation/reservoir-hydro.md#hyd-7-mid-term-schedule-rolling-horizon). When the configured solver is `ipopt`, `clarabel` or `scs`, HiGHS solves both, with the same `threads`, `time_limit` and `verbose` and without the keys of `options`; the master takes those of `master_problem.solver_options`, which are then HiGHS's.

| `power_flow_mode` | Problem class | Compatible solvers |
|-------------------|---------------|--------------------|
| `dcopf` (default), `dcopf_ac_verify` | LP (MIP in unit commitment) | `highs`, `gurobi`, `cplex`, `xpress`, `glpk`, `cbc`, `scip` |
| `acopf_soc`, `acopf_qc` | Convex SOCP / QC relaxation | `gurobi`, `cplex`, `xpress`, `clarabel`, `scs` (not `highs`: it has no second-order cones) |
| `acopf_sdp` | Semidefinite relaxation | `scs`, `clarabel` |
| `acopf_polar`, `acopf_rect` | Exact nonlinear AC-OPF | `ipopt` |

The master problem (capacity expansion) is always an LP and uses the same `solver` settings when the solver takes an LP formulation (first row of the table), and HiGHS otherwise.


---


## Configuration

### YAML Configuration

```yaml
solver:
  name: highs              # Solver name (lowercase)
  threads: 4               # Parallel threads
  time_limit: 3600         # Maximum solve time in seconds (0 = unlimited)
  gap: 0.01                # MIP relative optimality gap (1%)
  verbose: false           # Show solver output in the console
  options:                 # Solver-specific options (see Advanced Solver Options)
    solver_method: ipm
    run_crossover: 'on'
    ipm_optimality_tolerance: 1.0e-08
```

### Configuration Fields

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `name` | string | `"highs"` | One of `highs`, `gurobi`, `cplex`, `xpress`, `cbc`, `glpk`, `scip`, `clarabel`, `scs`, `ipopt` |
| `threads` | int | `4` | Threads for the solver. Ignored by GLPK, Clarabel, SCS and Ipopt; for SCIP it only affects concurrent mode. |
| `time_limit` | int | `10800` | Maximum solve time per model, in seconds; `0` = no limit (every solver, every model: dispatch windows and master problems). Ignored by SCS. Benders also keeps its own caps with `0`: 300 s per day subproblem, and 600 s per master solve until a master reaches them without a plan (that master and the later ones then get `time_limit`). |
| `gap` | float | `0.01` | MIP relative optimality gap (0.01 = 1%). Ignored for pure LP. Not passed to GLPK (set `mip_gap` in `options`). For Ipopt, the value is passed as its convergence tolerance `tol`. |
| `verbose` | bool | `false` | Print the solver log, at any `logging.console_level`. `esfex run -v` turns it on. |
| `options` | dict | `{}` | Solver-specific options (see [Advanced Solver Options](#advanced-solver-options)) |

### CLI Override

Override the solver from the command line without editing the YAML file:

```bash
esfex run -c config.yaml -s gurobi
```

The `options` block is kept; options that belong to a different solver are dropped with a warning (see below). Each dropped option is reported once per run, not for every window.

### Checking Available Solvers

```bash
esfex list-solvers
```

This lists all ten solvers with their availability and type (bundled or optional). Programmatically:

```python
from esfex.config.solver import detect_available_solvers

for name, available in detect_available_solvers().items():
    print(f"{name}: {'available' if available else 'not installed'}")
```

Detection reads the `[deps]` of ESFEX's Julia `Project.toml` and of the `esfex_solvers` environment that `esfex add-solver` writes to. It does not start Julia and does not look at Python packages such as `gurobipy`. It tells you what is installed, not whether a licence is valid.

`esfex info` starts Julia and actually loads HiGHS, Gurobi and CPLEX, which also catches licence problems for those two commercial solvers.


---


## Solver Installation

HiGHS, GLPK, Clarabel, SCS and Ipopt are dependencies of ESFEX's Julia project and are installed automatically with it. Nothing else is needed.

Gurobi, CPLEX, Xpress, CBC and SCIP are installed on demand:

```bash
esfex add-solver gurobi      # or cplex, xpress, cbc, scip
esfex list-solvers           # check
esfex remove-solver gurobi   # uninstall
```

`add-solver` adds the Julia package to a dedicated environment (`~/.julia/environments/esfex_solvers`, or under the first entry of `JULIA_DEPOT_PATH`), which ESFEX puts on Julia's load path at startup. It survives ESFEX upgrades. After installing, the command loads the package once, so a build or licence problem is reported immediately. See the [CLI reference](cli.md#esfex-add-solver).

!!! note
    Do not use `Pkg.add("Gurobi")` (or similar) in a Julia session to make a solver available to ESFEX. That installs into whichever environment is active in that session, which ESFEX does not load.

### Gurobi

1. Install Gurobi from [gurobi.com](https://www.gurobi.com/downloads/) and obtain a licence (free for academics at [gurobi.com/academia](https://www.gurobi.com/academia/academic-program-and-licenses/)); activate it with `grbgetkey <your-license-key>`.
2. Make sure `GUROBI_HOME` (and, for a non-default licence location, `GRB_LICENSE_FILE`) are set in the shell where you run the next step.
3. `esfex add-solver gurobi`

### CPLEX

1. Install IBM ILOG CPLEX Optimization Studio (free through the [IBM Academic Initiative](https://www.ibm.com/academic)).
2. Set `CPLEX_STUDIO_BINARIES` to the CPLEX binary directory, e.g. `export CPLEX_STUDIO_BINARIES=/path/to/cplex/bin/x86-64_linux`.
3. `esfex add-solver cplex`

### Xpress

1. Install FICO Xpress from [fico.com](https://www.fico.com/en/products/fico-xpress-optimization) and activate its licence.
2. `esfex add-solver xpress`

### CBC and SCIP

Open source, no licence needed:

```bash
esfex add-solver cbc
esfex add-solver scip
```

CBC is generally slower than HiGHS. SCIP is a research-grade MIP solver; its default LP solver is single-threaded.


---


## When to Use LP vs MIP

| Simulation component | Problem class | When used |
|---------------------|---------------|-----------|
| Master problem (capacity expansion) | LP | `development` mode (skipped in the other two modes) |
| Operational dispatch | LP | `development` (default) and `economic_dispatch` with `power_flow_mode: dcopf` |
| Operational dispatch with commitment | MIP | `simulation_mode: unit_commitment`, or `development` with `master_problem.use_uc_in_dispatch: true` |
| AC-OPF dispatch | SOCP / SDP / NLP | `power_flow_mode: acopf_*` (see the [compatibility table](#formulation-and-solver-compatibility)) |

### LP (Linear Programming)

Continuous variables only; solved to optimality within the solver tolerances regardless of the `gap` setting.

- **Used for**: capacity expansion planning and economic dispatch
- **Solver choice**: HiGHS handles LP well; all LP-capable solvers work
- **Performance**: large models usually solve in seconds to minutes

### MIP (Mixed-Integer Programming)

Adds binary commitment variables (on/off status, start-ups) with minimum up/down times. Computationally harder; may not reach optimality within the time limit.

- **Used for**: unit commitment
- **Solver choice**: Gurobi, CPLEX or Xpress if available; otherwise HiGHS. CBC, SCIP and GLPK are usually slower.
- **Performance**: exponential worst case; `gap` sets the accepted optimality tolerance

The master problem has no integer variables: retirements follow unit age (see [Core Concepts](../getting-started/concepts.md#age-based-retirement)) instead of binary decisions.


---


## Performance Tuning

### Thread Count

More threads help MIP (parallel branch-and-bound) and interior-point / barrier LP methods; simplex is mostly serial. The default is `threads: 4`. Suggested values:

| Mode | Suggested threads | Notes |
|------|-------------------|-------|
| Economic dispatch (LP) | 2-4 | Simplex is mostly single-threaded; IPM benefits from parallelism |
| Unit commitment (MIP) | 4-8 | Branch-and-bound benefits from more threads |
| Master problem (LP) | 2-4 | Similar to economic dispatch |
| Very large models (10+ nodes, 25 years) | 8-16 | More threads help presolve and barrier |

With HiGHS `solver_method: simplex`, Gurobi `method: primal_simplex`/`dual_simplex`, CPLEX `lp_method: primal_simplex`/`dual_simplex`/`network` or Xpress `DEFAULTALG: dual_simplex`/`primal_simplex`, the thread count has little effect (the Studio greys out the field). GLPK is always single-threaded.

Julia's own thread count is separate: ESFEX sets `JULIA_NUM_THREADS=4` if it is not already set.

### Time Limits

| Model Size | Suggested Limit | Notes |
|-----------|----------------|-------|
| Single node, 1 year | 300 s | Should solve in seconds |
| 3-5 nodes, 10 years | 1,800 s | Moderate problem size |
| 10+ nodes, 25 years | 3,600-7,200 s | Large problem; may need relaxed gap |
| MIP unit commitment | 600-1,800 s per window | Per rolling-horizon window |

A solve stopped by `time_limit` (or another limit) is used when the solver holds a feasible solution: a dispatch window or a master problem (perfect foresight, myopic year, stochastic, Benders master iteration) then logs a WARNING with the objective, the solver's bound and the gap, and the run goes on with that solution. A limit without a feasible solution stops the run with an error. A barrier solve without crossover has no feasible solution until it converges.

### MIP Gap

The solver stops when:

\[\frac{|BestBound - BestSolution|}{|BestSolution|} \leq gap\]

| Gap Value | Meaning | Speed | Accuracy |
|-----------|---------|-------|----------|
| 0.001 (0.1%) | Very tight | Slow | High |
| 0.01 (1%) | Good balance | Moderate | Good |
| 0.02 (2%) | Relaxed | Fast | Acceptable |
| 0.05 (5%) | Very relaxed | Very fast | Approximate |

For LP models, the solver always reaches exact optimality regardless of this setting.

### Large LP Master Problems

A multi-year master problem of a large system is one big LP (tens of millions of nonzeros). For it, interior point (barrier) without crossover is usually much faster than the simplex, and it uses all the threads.

**HiGHS.** A monolithic master whose configuration sets no LP method is solved by interior point on the augmented system, without crossover (`solver_method: ipm`, `hipo_system: augmented`, `run_crossover: 'off'`), the way PyPSA-Eur and GenX solve their expansion LP. The dispatch windows keep HiGHS's own choice (the dual simplex), and so does Benders for its master and subproblems. The log says it once: `Master LP method: HiGHS interior point on the augmented system, without crossover`. Masters of one case (HiGHS 1.16, 8 threads):

| Master | Variables | Dual simplex | Interior point, crossover off | Interior point, crossover on |
|--------|-----------|--------------|-------------------------------|------------------------------|
| 1 year, 12 [investment zones](master-problem.md#investment-zones) | 247,000 | 87 to 105 s | 21 s | 48 s |
| 1 year, per node | 379,000 | no feasible point in 1 h | 152 s | 413 s |
| 5 years, 12 investment zones | 1,236,000 | no feasible point in 1 h | 354 s | 2,744 s |

HiGHS's interior point (HiPO) solves a Newton system at each iteration, written either as the normal equations or as the augmented system, and by default it picks one from an estimate of the work. On the three masters of the table it picked the augmented system, and asking for it gives the same iterations and objective (one year with 12 zones: 16.7 s, against 20.3 s when HiGHS chooses and 60.5 s on the normal equations; five years: 320 s against 322 s). On a 26-year master of 10 million columns HiGHS 1.16.0 picked the normal equations and stopped after 290 s with `cannot create std::vector larger than max_size()` (`Model status: Solve error`), so the master asks for the augmented system. `hipo_system` came with HiGHS 1.12; an older HiGHS does not get the option.

A method written in the configuration stands: `solver_method` in `master_problem.solver_options` (the masters only) or in `solver.options` (every solve); `choose` sets none. The method and its crossover come together: with no method set, a `run_crossover` of `solver.options` does not reach the master (the Studio writes HiGHS's `on` in every project), and one in `master_problem.solver_options` does. A `hipo_system` written in either stands (`choose` gives the choice back to HiGHS).

```yaml
master_problem:
  solver_options:
    solver_method: simplex   # the dual simplex, a vertex solution
    # or keep the interior point and add crossover:
    # run_crossover: 'on'
```

The interior point's solution is not a vertex. Where several nodes or zones tie, they share a build that the simplex gives to one of them (the master of one year and 12 zones above: the same 1,789 MW and the same dispatch cost within 1e-6, as 132 investment entries instead of 44); builds of 1e-3 MW or less are dropped; and a constraint that is tight with nothing to price (a storage limit where no storage is built) gets a dual from the middle of its range, where the simplex reports zero, so the [binding report](master-problem.md#why-did-the-master-build-this-binding-constraints-and-duals) can name more families.

The interior point without crossover does not decide every master. On small masters whose costs span many orders of magnitude HiGHS stops with `no progress` and an unknown model status, which reaches ESFEX as `OTHER_ERROR`: 3 of the 249 master solves of ESFEX's Julia tests end that way under this method. ESFEX chose the method, so its failure does not end the run. The master is first solved once more with IPX alone, as any HiGHS master that ends `OTHER_ERROR` ([Numerical Trouble in a Master Problem](#numerical-trouble-in-a-master-problem)); that solves two of those three. A master still undecided (the third: two buses whose one unit holds a pooled static reserve) is solved again from a cold start with HiGHS's simplex (`solver: simplex`, the dual simplex unless `simplex_strategy` says otherwise), and the log says so:

```
Warning: Master problem: the solve ended OTHER_ERROR (kHighsModelStatusUnknown); solving again with solver = ipx, run_crossover = off
Master problem: second solve OTHER_ERROR
Warning: Master problem: the solve ended OTHER_ERROR (kHighsModelStatusUnknown) without deciding the problem. The configuration sets no LP method, so solving again with solver = simplex
Master problem: solve with the fallback method OPTIMAL
```

It is the rule of HiGHS's own solver selection: when HiGHS picks the interior point by itself and it ends in an error, with an unknown status or without telling unbounded from infeasible, the simplex follows. The same endings start the solve with the simplex here (`OTHER_ERROR`, `NUMERICAL_ERROR`, `INFEASIBLE_OR_UNBOUNDED`); a master that ends optimal, infeasible, unbounded or at a limit is not solved again. The simplex gives a vertex solution, and on a large master it can take far longer than the interior point did (the table above), within `solver.time_limit`. A method written in the configuration is the user's choice and no other follows it: its status stands.

**Gurobi.** A monolithic master whose configuration sets no LP method is solved by barrier without crossover (`method: barrier`, `crossover: off`). The dispatch windows keep Gurobi's own choice, and so does Benders for its master and subproblems. The log says it once: `Master LP method: Gurobi's barrier, without crossover`. For an LP Gurobi's own choice (`method: auto`) is the concurrent optimizer: barrier shares the threads with the simplex, and a crossover follows it. Masters of a 136-node case (Gurobi 13, 8 threads; time of the whole master solve, reading its solution included):

| Master | `method: auto` | Barrier, crossover off |
|--------|----------------|------------------------|
| 1 year | 7.4 s | 4.3 s |
| 5 years | 52 s | 32 s |
| 10 years | 280 s | 89 s |

The objectives agree within 2 × 10⁻⁶. On a 26-year master of 2.7 million variables (10 threads, the solver alone) barrier takes 193 s; with `method: auto` barrier ended at 210 s, and the crossover and the simplex after it had not ended at 2,005 s.

A method written in the configuration stands, as with HiGHS: `method` (or Gurobi's own `Method`) in `master_problem.solver_options` or in `solver.options`; `auto` (`-1`) sets none, since the Studio writes it in every Gurobi project. With no method set, a `crossover` of `solver.options` does not reach the master, and one in `master_problem.solver_options` does. To have Gurobi's concurrent optimizer, or a vertex solution, in the master:

```yaml
solver:
  name: gurobi
  threads: 16
  time_limit: 21600
master_problem:
  solver_options:
    method: concurrent   # barrier and simplex side by side, with crossover
    # or keep the barrier and add its crossover:
    # crossover: auto
```

Without crossover the solution is the barrier's interior point, accurate to `bar_conv_tol` (default 1e-8): investments and costs are reliable, but the solution is not a vertex, so more units can be partly built or dispatched than in a simplex solution. Until barrier ends there is no plan to use if `solver.time_limit` stops it.

A master that barrier does not decide is first solved once more with the homogeneous algorithm, as any Gurobi master ([Numerical Trouble in a Master Problem](#numerical-trouble-in-a-master-problem)). If ESFEX chose the method and the master is still undecided (`NUMERICAL_ERROR`, `LOCALLY_SOLVED` or `INFEASIBLE_OR_UNBOUNDED`), it is solved again from the start with Gurobi's own choice and its crossover, with a WARNING.

`solver.options` apply to every solve of the run, the dispatch windows too, where the default method is often faster on the small window LPs. `master_problem.solver_options` apply to the master solves only (monolithic, TSAM, stochastic, MGA, myopic, the NPV-retirement re-solves, and the Benders master and subproblems), merged over `solver.options`: a key in both takes the master's value, the other keys of `solver.options` still apply. The dispatch windows keep `solver.options`. `name`, `threads`, `time_limit`, `gap` and `verbose` are shared.

### LP Method Selection

| Method | Best for | Notes |
|--------|----------|-------|
| Dual simplex | Default choice | Fast for most problems; warm-starts well |
| Primal simplex | Problems with many constraints | Alternative when dual simplex struggles |
| Barrier / IPM [**[4]**](../reference/bibliography.md#ref4) | Large problems | Parallelizes well; may need crossover for a vertex solution |
| Concurrent | When unsure | Runs several methods in parallel (Gurobi) |

Example for HiGHS:

```yaml
solver:
  name: highs
  options:
    solver_method: ipm    # interior point method
    run_crossover: 'on'   # crossover to a vertex solution
```

If `solver_method` is not set, the dispatch runs HiGHS's own choice, on an LP the dual simplex (the monolithic master runs interior point on the augmented system, without crossover, see [Large LP Master Problems](#large-lp-master-problems)). The dual simplex's time grows about as the square of the horizon, so for one large LP (a dispatch window of several weeks, a year in one window) interior point without crossover is much faster:

```yaml
solver:
  name: highs
  options:
    solver_method: ipm
    run_crossover: 'off'
```

One dispatch window of a network (136 buses, HiGHS 1.16, 8 threads):

| Window | Variables | `choose` (dual simplex) | `ipm`, crossover off | `ipm`, crossover on |
|--------|-----------|-------------------------|----------------------|---------------------|
| 1 week | 176,000 | 7 s | 4 s | 13 s |
| 4 weeks | 703,000 | 80 s | 22 s | 169 s |
| 8 weeks | 1,406,000 | 320 s | 44 s | 729 s |

The three reach the same objective (within 1e-8). A year in one window (9.2 million variables) took 385 s and 23 GB of memory with `ipm` and crossover off. A year of 48 h rolling windows gains nothing (9 min with either method): each window is a small LP.

On a network of hundreds of buses a 48 h window is already a large LP, and interior point pays off there too. The first window, solved once with 4 threads:

| Network | Variables | `choose` (dual simplex) | `hipo`, crossover off |
|---------|-----------|-------------------------|-----------------------|
| 61 buses | 55,000 | 1.2 s | 3.7 s |
| 443 buses, 3 h steps | 190,000 | 33 s | 17 s |
| 160 buses | 244,000 | 82 s | 28 s |
| 1,280 buses | 950,000 | not finished in 900 s | 113 s |

In the three that both methods solved, the objective is the same (within 1e-8) and the nodal prices differ by more than 1 $/MWh in 1 to 5 % of the bus-hours, where the optimum has more than one set of prices. On small systems keep `choose`: on the network of 61 buses a window of a rolling run took 1.9 s with it and 6.1 s with `hipo` (medians).

Without crossover the solution is not a vertex. Values that are zero in a simplex solution come out as small positive numbers (a thousandth of a MWh of curtailment in a year, builds of 1e-12 MW), and where costs tie, units share an output that a simplex solution gives to one. On some models HiGHS also reports a finished solve as `Unknown` (the run stops with `OTHER_ERROR`) because its primal and dual objectives differ by more than its tolerance; go back to `choose` for that model. Crossover gives a vertex, but on these LPs it took longer than the dual simplex.


---


## Advanced Solver Options

Each solver exposes tunable parameters through the `options` dictionary. The tables list the options the Studio offers; the key in the first column is what you write in `options`.

**Method-specific options.** Some options apply to some LP algorithms only (column *Applies when*, or the *Method-specific* line under a table). With another method selected, the option is dropped with a warning in the log (once per run). With the method on the solver's own choice (`choose` in HiGHS, `auto` in the others) the option is passed when that column or line lists it, and takes effect if the solver runs that algorithm: `simplex_scale_strategy` applies to the dispatch under `choose`, and is dropped with `solver_method: ipm`. The monolithic master runs `ipm` (HiGHS) or `barrier` (Gurobi) unless a method is set, so it takes no simplex option. The method may be written as its name (`method: barrier`) or, as the Studio saves it, as the solver's value (`Method: 2`).

Keys that are not in any table are passed to the solver unchanged, so any native solver parameter can be set. Keys that belong to another solver's table are dropped with a warning (this keeps a Gurobi option from breaking a HiGHS run after `-s highs`).

### HiGHS Options

| Option | Type | Values | Default | Applies when | Description |
|--------|------|--------|---------|--------------|-------------|
| `presolve` | combo | `off`, `on`, `choose` | `choose` | always | Presolve reduction |
| `solver_method` | combo | `choose`, `simplex`, `ipm`, `ipx`, `hipo`, `pdlp` | `choose` | always | LP algorithm; `choose`: HiGHS's own for the dispatch, interior point on the augmented system, without crossover, for the monolithic master |
| `parallel` | combo | `choose`, `off`, `on` | `choose` | always | Parallel computation |
| `simplex_strategy` | combo | `choose`, `dual_serial`, `dual_sip`, `dual_pami`, `primal` | `choose` | `solver_method: choose` or `simplex` | Simplex variant |
| `run_crossover` | combo | `off`, `choose`, `on` | `on` | `solver_method: choose`, `ipm`, `ipx` or `hipo` | Crossover after interior point |
| `primal_feasibility_tolerance` | float | 1e-10 to 1.0 | 1e-7 | always | Primal feasibility tolerance. The interior-point methods stop on the smaller of the two feasibility tolerances, and HiGHS checks the solution of every method against both |
| `dual_feasibility_tolerance` | float | 1e-10 to 1.0 | 1e-7 | always | Dual feasibility tolerance (as above) |
| `ipm_optimality_tolerance` | float | 1e-12 to 1.0 | 1e-8 | `solver_method: choose`, `ipm`, `ipx` or `hipo` | IPM optimality tolerance |
| `pdlp_scaling_mode` | combo | `off`, `ruiz`, `l2`, `ruiz_l2`, `pc`, `ruiz_pc`, `l2_pc`, `ruiz_l2_pc` | `ruiz_pc` | `solver_method: choose` or `pdlp` | PDLP scaling (Ruiz, L2, Pock-Chambolle) |
| `pdlp_iteration_limit` | int | 0 to 2,147,483,647 | 2,147,483,647 | `solver_method: choose` or `pdlp` | Max PDLP iterations |
| `simplex_iteration_limit` | int | 0 to 2,147,483,647 | 2,147,483,647 | `solver_method: choose` or `simplex` | Max simplex iterations |
| `simplex_scale_strategy` | combo | `off`, `choose`, `equilibration`, `forced_equilibration`, `max_value` | `choose` | `solver_method: choose` or `simplex` | Scaling strategy |

When `solver_method: simplex` is set, ESFEX also turns crossover off. With no method set, the monolithic master runs `ipm` with `hipo_system: augmented` and crossover off (see [Large LP Master Problems](#large-lp-master-problems)). `hipo_system` (`choose`, `augmented`, `normaleq`) is HiGHS's own option for the Newton system of `ipm` and `hipo`; it is not in the table and is passed as written.

### Gurobi Options

| Option | Type | Values | Default | Description |
|--------|------|--------|---------|-------------|
| `method` | combo | `auto`, `primal_simplex`, `dual_simplex`, `barrier`, `concurrent` | `auto` | LP method |
| `presolve` | combo | `auto`, `off`, `conservative`, `aggressive` | `auto` | Presolve level |
| `crossover` | combo | `auto`, `off` | `auto` | Crossover after barrier |
| `numeric_focus` | combo | `auto`, `moderate`, `aggressive` | `auto` | Numerical precision focus |
| `scale_flag` | combo | `auto`, `off`, `moderate`, `aggressive` | `auto` | Scaling level |
| `bar_conv_tol` | float | 1e-12 to 1.0 | 1e-8 | Barrier convergence tolerance |
| `feasibility_tol` | float | 1e-9 to 1e-2 | 1e-6 | Feasibility tolerance |
| `optimality_tol` | float | 1e-9 to 1e-2 | 1e-6 | Optimality tolerance |
| `heuristics` | float | 0.0 to 1.0 | 0.05 | Time fraction for MIP heuristics |
| `iteration_limit` | int | 0 to 2,147,483,647 | 2,147,483,647 | Max iterations |

Method-specific: `crossover` and `bar_conv_tol` need `method: auto`, `barrier` or `concurrent`; `iteration_limit` needs `method: auto`, `primal_simplex`, `dual_simplex` or `concurrent`.

With `method: auto`, Gurobi solves an LP with its concurrent optimizer: barrier and simplex run side by side and share the threads, and `crossover: off` only applies if barrier finishes first. With `crossover: off` and `method: auto` the log recommends `method: barrier` (once per run). The monolithic master runs barrier without crossover unless a method is set. See [Large LP master problems](#large-lp-master-problems).

### CPLEX Options

| Option | Type | Values | Default | Description |
|--------|------|--------|---------|-------------|
| `lp_method` | combo | `auto`, `primal_simplex`, `dual_simplex`, `barrier`, `network` | `auto` | LP method |
| `presolve` | combo | `on`, `off` | `on` | Presolve |
| `numerical_emphasis` | combo | `off`, `on` | `off` | Numerical emphasis |
| `scale` | combo | `equilibration`, `off`, `aggressive` | `equilibration` | Scaling |
| `feasibility_tol` | float | 1e-9 to 1e-1 | 1e-6 | Feasibility tolerance |
| `optimality_tol` | float | 1e-9 to 1e-1 | 1e-6 | Optimality tolerance |
| `barrier_conv_tol` | float | 1e-12 to 1e-1 | 1e-8 | Barrier convergence tolerance |
| `mip_emphasis` | combo | `balanced`, `feasibility`, `optimality`, `best_bound`, `hidden_feasibility` | `balanced` | MIP solving emphasis |

Method-specific: `feasibility_tol` and `optimality_tol` need `lp_method: auto`, `primal_simplex`, `dual_simplex` or `network`; `barrier_conv_tol` needs `lp_method: auto` or `barrier`. CPLEX ignores `solver.verbose` in the dispatch windows; the master solves follow it.

### GLPK Options

| Option | Type | Values | Default | Description |
|--------|------|--------|---------|-------------|
| `msg_lev` | combo | `off`, `errors`, `normal`, `verbose` | `normal` | Message verbosity |
| `meth` | combo | `primal_simplex`, `dual_simplex`, `dual_primal` | `primal_simplex` | LP method |
| `presolve` | combo | `off`, `on` | `on` | Presolve |
| `tol_bnd` | float | 1e-12 to 1e-1 | 1e-7 | Primal tolerance |
| `tol_dj` | float | 1e-12 to 1e-1 | 1e-7 | Dual tolerance |
| `tol_piv` | float | 1e-12 to 1.0 | 1e-10 | Pivot tolerance |
| `it_lim` | int | 0 to 2,147,483,647 | 2,147,483,647 | Iteration limit |
| `mip_gap` | float | 0.0 to 1.0 | 0.0 | MIP gap (`solver.gap` is not passed to GLPK) |

### CBC Options

| Option | Type | Values | Default | Description |
|--------|------|--------|---------|-------------|
| `logLevel` | combo | `off`, `minimal`, `normal`, `verbose` | `minimal` | Log level |
| `primalTolerance` | float | 1e-10 to 1.0 | 1e-7 | Primal tolerance |
| `dualTolerance` | float | 1e-10 to 1.0 | 1e-7 | Dual tolerance |
| `ratioGap` | float | 0.0 to 1.0 | 0.0 | MIP gap |

### SCIP Options

| Option | Type | Values | Default | Description |
|--------|------|--------|---------|-------------|
| `display/verblevel` | combo | `off`, `errors`, `warnings`, `normal`, `full` | `off` | Verbosity |
| `presolving/maxrounds` | combo | `off`, `default`, `aggressive` | `default` | Presolve rounds |
| `separating/maxrounds` | combo | `off`, `default`, `aggressive` | `default` | Cut separation rounds |
| `numerics/feastol` | float | 1e-12 to 1e-1 | 1e-6 | Feasibility tolerance |
| `numerics/dualfeastol` | float | 1e-12 to 1e-1 | 1e-7 | Dual feasibility tolerance |
| `lp/scaling` | combo | `off`, `on` | `on` | LP scaling |

### Xpress Options

| Option | Type | Values | Default | Description |
|--------|------|--------|---------|-------------|
| `OUTPUTLOG` | combo | `off`, `on` | `off` | Output log |
| `PRESOLVE` | combo | `off`, `on` | `on` | Presolve |
| `DEFAULTALG` | combo | `auto`, `dual_simplex`, `primal_simplex`, `barrier` | `auto` | LP algorithm |
| `SCALING` | combo | `off`, `row_col`, `aggressive` | `row_col` | Scaling |
| `FEASTOL` | float | 1e-12 to 1e-1 | 1e-6 | Feasibility tolerance |
| `OPTIMALITYTOL` | float | 1e-12 to 1e-1 | 1e-6 | Optimality tolerance |
| `BARGAPSTOP` | float | 1e-12 to 1.0 | 1e-8 | Barrier gap stop |

Method-specific: `BARGAPSTOP` needs `DEFAULTALG: auto` or `barrier`.

### Clarabel, SCS and Ipopt

These have no option tables; any key in `options` is passed to the solver as a native parameter. ESFEX sets `time_limit` and `verbose` for Clarabel, which it gives the problem in [units of its own](../formulation/ac-power-flow.md#units-for-clarabel), and its `static_regularization_constant` in `acopf_sdp` mode; `max_iters = 100000`, `eps_abs = eps_rel = 1e-6` and `verbose` for SCS; `max_cpu_time`, `tol` (from `solver.gap`) and `print_level` for Ipopt. Because `gap` defaults to 0.01, set a tighter value (e.g. `gap: 1.0e-6`) when running Ipopt.


---


## Numerical Stability

Optimization models can have wide coefficient ranges due to mixing different physical quantities and cost scales:

| Quantity | Typical Range | Units |
|----------|--------------|-------|
| Generator fuel costs | 3-100 | $/MWh |
| Maintenance (variable O&M) costs | 1-50 | $/MWh |
| Fixed O&M costs | 10,000-150,000 | $/MW·yr |
| Investment costs | 100,000-2,000,000 | $/MW |
| Penalty coefficients | 100-10,000,000 | $/MWh or $/MW |
| Power outputs | 0-1,000 | MW |
| Energy capacity | 0-10,000 | MWh |

This creates a coefficient range spanning 6-9 orders of magnitude, which can cause numerical difficulties.

### Scaling Strategy

HiGHS uses automatic scaling by default. Other solvers also enable scaling. If you encounter numerical issues, try:

**HiGHS** (simplex scaling):
```yaml
solver:
  name: highs
  options:
    simplex_scale_strategy: forced_equilibration
```

**Gurobi**:
```yaml
solver:
  name: gurobi
  options:
    scale_flag: aggressive     # Aggressive scaling
    numeric_focus: aggressive  # Prioritize numerical accuracy
```

**CPLEX**:
```yaml
solver:
  name: cplex
  options:
    scale: aggressive
    numerical_emphasis: 'on'
```

### Guidelines for Numerical Stability

1. **Keep penalty values reasonable**: Penalties above 10,000,000 can cause solver stalls or numerical warnings. The recommended range is 100-1,000,000. Note that `penalties.loss_of_load` defaults to 10,000,000 $/MWh when not set.

2. **Check coefficient ranges**: Ensure that the ratio between the largest and smallest non-zero coefficients is less than 10^6.

3. **Enable presolve**: Presolve reduces problem size and can improve numerical properties. It is on by default for all solvers.

4. **Use appropriate tolerances**: The default tolerances (1e-7 for primal/dual, 1e-8 for barrier) are suitable for most models. Only tighten them if you observe solution quality issues.

5. **Monitor solver output**: Enable `verbose: true` (or run with `esfex run -v`) for solver diagnostics.

### Numerical Trouble in a Master Problem

A barrier run without crossover can lose its way on a large master although the model is feasible: it ends "Numerical trouble encountered" (termination `NUMERICAL_ERROR`), or it stalls short of its tolerances and returns its best iterate ("Sub-optimal termination", Gurobi `SUBOPTIMAL`, which JuMP reports as `LOCALLY_SOLVED`). The master takes only an optimal plan, so either stopped a myopic run. When a master solve (every master mode, MGA included; Benders excepted) ends `NUMERICAL_ERROR` or `LOCALLY_SOLVED` with Gurobi, ESFEX solves it once more with Gurobi's homogeneous barrier (`BarHomogeneous = 1`, the solver's own advice), with a WARNING in the log, and sets the parameter back afterwards. With [quadratic line losses](../formulation/dc-power-flow.md#quadratic-losses) this applies to each solve: one after the first that is still not optimal gives way to the solve before it, which is solved again, with a WARNING. Other solvers keep the status of the solve (and give way in the same case). The dispatch windows are solved the same way: a window's solve that ends `NUMERICAL_ERROR` or `LOCALLY_SOLVED` with Gurobi is solved once more with the homogeneous barrier. A window still `LOCALLY_SOLVED` after that keeps its feasible point (its cost may lie above the optimum), with a WARNING naming the window, its year and first hour; the run goes on. (Ipopt's `LOCALLY_SOLVED`, its normal answer on the AC models, is kept without a warning.) On a myopic run with representative days, a 2037 master that differed from the one just solved only in 50 loss coefficients stalled after 117 barrier iterations; the homogeneous barrier solved it to optimality in 136, and the year's plan was found.

**HiGHS.** HiGHS's barrier (HiPO, then IPX as its fallback) can stop with "ipm no progress" short of its tolerances. With `run_crossover: off` HiGHS then returns its last iterate with model status Unknown, which JuMP reports as `OTHER_ERROR` with a feasible point. The last iterate can also be infeasible (`OTHER_ERROR` with an infeasible point); a dispatch window that ends so leaves its year without dispatch. ESFEX solves a master that ends `OTHER_ERROR` once more with IPX alone and crossover off (`solver = "ipx"`, `run_crossover = "off"`), and a dispatch window with the dual simplex (`solver = "simplex"`, `simplex_strategy = 1`), with a WARNING, and sets the parameters back afterwards; it does not when the solve already ran with those values. On the dispatch windows of one case (48 h, 0.2 M rows) IPX without crossover stalled again in each of the 59 windows it retried; the dual simplex solved each of six windows where HiPO had stopped short, two of them with an infeasible last iterate, in 10-16 s. The retry starts cold (HiGHS forgets its last solution and basis first): HiPO leaves a basis behind, and from it the dual simplex skipped presolve (0.19 M rows instead of 0.02 M) and took 90-565 s per window. On a one-year master (representative days, 0.9 M rows, HiGHS 1.15.1, 6 threads) HiPO stopped after 12 min at 1.5 % above the optimum; IPX alone reached the optimum in 24 min. Every other variant failed: crossover on (after HiPO, IPM or IPX) and plain simplex ended after 68-112 min with the dual simplex breaking down numerically. IPX is not deterministic with several threads: on the same master it can also stall, and the run then stops at that year as before. On large masters Gurobi remains the reliable choice. A monolithic master solved by the method ESFEX chose (interior point without crossover, when the configuration sets no LP method) and still undecided after that solve with IPX (`OTHER_ERROR`, `NUMERICAL_ERROR` or `INFEASIBLE_OR_UNBOUNDED`) is solved again with the simplex: see [Large LP Master Problems](#large-lp-master-problems).

The master itself avoids the causes found on myopic runs: a line's loss segments are bounded unless its corridor can be expanded without limit (unbounded segments let the barrier iterates run to 10⁶ MW, see [DC power flow](../formulation/dc-power-flow.md)); the renewable ratio that links one year's growth cap to the next is not a row with the year's demand (MWh, ~10⁷) as a coefficient; and capacities of at most 10⁻³ MW or MWh that a solve reports are read as 0, so a myopic year does not carry them as existing units into the next year's model (see [Master Problem](master-problem.md)).

An availability below 0.001 (a solar plant at dawn, 1.4·10⁻⁴) reaches the master and the dispatch as 0 (`AVAILABILITY_FLOOR` in `esfex.bridge.converters`). Each such value is the coefficient of a row `output ≤ availability × capacity`, far below the model's others. On a representative-day master of 0.9 M rows, 272 of them made HiPO stall at a 4 % gap in every one of five solves (three then reached the optimum through the restart with IPX, in about 690 s); with them at 0, HiPO converged in each of five solves, in about 290 s, to the same objective. The energy given up is under 0.1 % of capacity in those steps.


---


## Common Solver Errors and Troubleshooting

### Solver Stall (No Progress)

| Symptom | Cause | Fix |
|---------|-------|-----|
| Solver runs for hours with no improvement | Penalty too high (e.g., `penalties.fre_penetration_loss: 600000000`) | Reduce penalty coefficients to < 1,000 |
| HiGHS writes `Restarting with IPX` in a master of several years with a high `penalties.investment_budget_violation` | HiPO, HiGHS's interior point, gives up after a few iterations without progress. On a 3-year master of 136 buses (`budget_scope: total`), HiGHS 1.16.0 ended optimal in 40 minutes at 10 $ per $; at 100 HiPO gave up and IPX had not finished after 40 minutes | Use Gurobi, which solved the same master at 100, or lower the price |
| Simplex cycling | Degenerate problem | Switch to barrier method: `solver_method: ipm` |
| MIP not finding feasible solutions | Tight constraints | Increase `time_limit`, relax `gap`, or use a faster solver |

### Infeasible Model

```
Model status: INFEASIBLE
```

No solution satisfies all constraints simultaneously. Common causes:

1. **Conflicting constraints**: Demand exceeds available generation capacity plus loss-of-load penalty budget. Check that demand data is correct and generators have sufficient capacity.

2. **Reserve requirements too high**: Static or dynamic reserve requirements may be impossible to meet. Try reducing `nodes.reserve_static` or `nodes.reserve_dynamic`.

3. **Missing fuel supply**: Generators may not have fuel available. Check fuel entry points and supply constraints.

4. **Debug strategy**: Enable verbose output (`verbose: true`) and check which constraints are binding. Some solvers (Gurobi, CPLEX) can compute an Irreducible Infeasible Subsystem (IIS) to identify conflicting constraints.

### Unbounded Model

```
Model status: UNBOUNDED
```

The objective can decrease without limit, typically indicating a modeling error:

1. **Variables without upper bounds**: Check that all power output variables have appropriate capacity bounds.
2. **Missing constraints**: Ensure generator output is constrained by rated power and availability.
3. **Sign errors**: Verify that costs are positive and penalties are positive.

### Numerical Warnings

```
WARNING: Numerical issues detected
```

The solver encountered precision issues during solution:

1. **Wide coefficient range**: Check penalty/cost ratios. Reduce the largest penalties.
2. **Enable scaling**: For HiGHS with the simplex, set `simplex_scale_strategy: forced_equilibration`.
3. **Increase tolerance**: Slightly relax feasibility tolerances if the solution is acceptable.
4. **Switch method**: Try barrier method instead of simplex (or vice versa).

### Very Slow MIP

If MIP problems (unit commitment) are excessively slow:

1. **Increase gap**: Set `gap: 0.02` or `gap: 0.05` to accept near-optimal solutions
2. **Reduce problem size**: Use fewer rolling horizon hours, or switch to `development` mode (LP)
3. **Use a better solver**: Switch from GLPK/CBC to HiGHS or Gurobi
4. **Reduce binary variables**: ESFEX's master problem is pure LP. MIP is only used in unit commitment mode and with `master_problem.use_uc_in_dispatch: true`

### Out of Memory

Large multi-year, multi-node models can consume significant memory:

1. **Reduce temporal resolution**: Use `resolution_hours: 6` instead of `resolution_hours: 1`
2. **Reduce rolling horizon window**: Use `rolling_horizon_hours: 24` instead of `48`
3. **Fewer representative days**: Reduce `representative_days` in master problem config
4. **Limit threads**: Each thread uses memory for its own copy of the problem data. Reducing thread count reduces memory.


---


## Memory Considerations for Large Models

| Factor | Memory Impact | Typical Contribution |
|--------|--------------|---------------------|
| Number of nodes | Quadratic (adjacency matrix) | Moderate |
| Number of generators | Linear per node | Moderate |
| Number of hours | Linear | Large (dominant factor) |
| Number of years (master problem) | Linear | Moderate |
| Number of binary variables (MIP) | Adds branch-and-bound tree | Large for MIP |

Approximate memory requirements:

| Model Size | LP Memory | MIP Memory |
|-----------|-----------|------------|
| 1 node, 1 year, 48h windows | ~100 MB | ~200 MB |
| 5 nodes, 10 years | ~500 MB | ~2 GB |
| 10 nodes, 25 years | ~2 GB | ~8 GB |
| 50 nodes, 25 years | ~10 GB | ~40+ GB |


---


## Solver Log Interpretation

### Enabling Verbose Output

```yaml
solver:
  verbose: true
```

Or run with `esfex run -c config.yaml -v`.

### HiGHS Log Example

```
Running HiGHS 1.7.0
Solving LP
Using EKK dual simplex solver - serial
  Iteration        Objective     Infeasibilities  Num
          0    0.0000000000e+00 Pr: 1460(3.5e+04) 0s
       1200    8.5432100000e+06 Pr: 0(0)           2s
Solving report
  Status            Optimal
  Primal bound      8.5432100000e+06
  Dual bound        8.5432100000e+06
  Solution status   feasible
  Timing            1.85 (total)
```

Key information:
- **Iteration count**: Higher counts may indicate scaling issues
- **Primal infeasibilities** (`Pr:`): Should reach 0 at optimality. If stuck above 0, there may be numerical issues
- **Status**: `Optimal` = solved successfully, `Infeasible` = no feasible solution, `Time limit` = stopped early

### Gurobi Log Example

```
Optimize a model with 15000 rows, 25000 columns and 75000 nonzeros
Presolve removed 3000 rows and 5000 columns
Presolved: 12000 rows, 20000 columns, 60000 nonzeros

Iteration    Objective       Primal Inf.    Dual Inf.      Time
       0    0.0000000e+00   3.500000e+04   0.000000e+00      0s
    1500    8.5432100e+06   0.000000e+00   0.000000e+00      2s

Solved in 1500 iterations and 1.8 seconds
Optimal objective  8.543210000e+06
```

Key information:
- **Presolve reduction**: Shows how much the model was simplified. Large reductions are good.
- **Primal/Dual Inf.**: Both should reach 0.
- **Iteration count vs. column count**: If iterations >> columns, the model may have numerical issues.

### Understanding Objective Values

The objective value represents total system cost in dollars. Reasonable ranges depend on system size:

| System Size | Typical Objective (per year) |
|------------|----------------------------|
| Small island (50 MW) | $5M - $50M |
| Medium system (500 MW) | $50M - $500M |
| Large system (5 GW) | $500M - $5B |

If the objective is unexpectedly low (e.g., $50 for a real system), this may indicate a modeling error such as free generation from unconstrained variables. If it is unexpectedly high, check for excessive penalty costs driving the solution.
