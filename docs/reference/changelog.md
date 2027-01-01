# Changelog

All notable changes to **ESFEX** are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Per-release notes are also published on the
[GitHub Releases page](https://github.com/Net-Zero-Horizon/ESFEX/releases).

## [Unreleased]

## [0.5.0] — 2027-01-01

### Highlights

- **Plans, windows and starts are faster.** The master writes a line's
  limits only when a flow passes them: a 26-year plan of a 136-node case
  with 266 branches went from 2,400 to 928 s with HiGHS. With Gurobi, a
  10-year master of a 136-node case went from 280 to 89 s. ESFEX's Julia
  code is loaded compiled: with Julia 1.13 and Gurobi, a run of a 136-node
  case reaches the end of its first dispatch window in 38 s. `esfex
  precompile` compiles the package ahead of a run.
- **The plan solves on the buses of the network,** with the lines,
  transformers and converters of the dispatch, not on one bus per node, so
  what limits the dispatch limits the plan.
- **Renewable targets hold in the years that have one.**
  `target_re_penetration_by_year` names them; in perfect foresight the plan
  chooses the share of the others. A system linked to others counts its net
  imports in its share.
- **Reserves.** A battery holds reserve only within the energy it stores,
  for the hours of `reserve_duration`. Each system switches its operating
  reserve (`operating_reserve`, on) and the plan's firm-capacity rule
  (`planning_reserve`, off by default). A critical day of the plan stands
  for the days of the year most like it.
- **What the master builds can take years to build.** With `lead_time`
  (`transference_lead_time` for lines, `reservoir_lead_time` for a
  reservoir expansion) a build enters service that many years after the
  decision, its cost is spent over the construction years and its
  annuities include their interest, in perfect foresight and in myopic
  mode. `in_service_year` puts an existing unit in service in a later year
  of the run.
- **The dispatch holds the plan's annual limits.** With
  `budget_scope: total`, a year's dispatch has the operating budget that
  the plan's investment leaves of `max_annual_investment`, and in a
  `development` run it keeps to the growth cap of the renewable share
  (`max_annual_increment`). The year's mid-term run, which gave the rolling
  windows their reservoir levels, also gives them the year's budget and the
  energy of the cap; with the fuel supply chain on, the windows still share
  the budget by demand.
- **Line losses are quadratic by default.** Each line loses `r·F²` of its
  flow, found by successive linearisation, and the nodal prices include the
  marginal losses. `loss_model: pwl` is PyPSA's piecewise-linear model in
  one solve, and the loss repair is gone.
- **Benders decomposes the master by day, in several processes.** Each
  modelled day of each year is a subproblem, as in the Benders decomposition
  of GenX, with the days, weights and prices of the monolithic master. Over
  25 years of a 136-node case it converged 0.0005 % above the monolithic
  master's cost.
- **The AC-OPF modes and the SCOPF on real networks.** The SOC and QC
  relaxations and the SCOPF add only the limits in use, the SDP relaxation
  is written clique by clique and the exact AC-OPF starts from the DC
  dispatch. The five AC modes write their flows and losses, the results
  file holds the AC power flow verification, and the SCOPF sees
  transformers and scheduled outages.
- **Limits on the flow of a group of lines** (`transmission_interfaces`),
  in the master, the dispatch and the AC-OPF modes. An inter-system link
  has its own cost, limit and current type, the flow of a DC line is
  controlled, and each system of a joint run pays its own prices.
- **MGA and SPORES as published.** Hop-Skip-Jump is DeCarolis's objective
  and SPORES the scores' loop of Lombardi et al., computed as Calliope 0.7
  does. Three objectives are removed, each alternative reports the Gini of
  its builds, and a run that asks for alternatives and gets none ends with
  an error.
- **The Risk & Resilience Workbench reads published hazard maps** (STORM,
  GEM, WRI Aqueduct Floods, the Global Tsunami Model, GFED5.1). The risk
  coefficient is the expected share of a year an element is in service, as
  Hazus computes the loss of function; candidate technologies get one per
  node, and the resilience metrics are the LOLE and the EENS of a year.
- **The Grid Builder on large countries.** pyosmium filters an OSM extract
  (one of 295 MB: from 285 s to 12 s), a country is fetched with its coast
  and sea and without a limit of features, and the bundled infrastructure
  database gives the frequency converter stations and the rated power of
  HVDC links. A node delivers its demand at every one of its substations,
  and the voltage levels of a reduced node are joined inside it.
- **Solar and wind resources come from solarex and windrex** (0.3.0 or
  later), with ERA5 as a weather source of its own. Solar profiles are
  those of a tilted panel, and those from Open-Meteo no longer come one
  hour late.
- **The LCOE of the results is a levelised cost,** one figure per node and
  year with the investment annuities the master charges. Scripts that read
  `lcoe/` by hour have to read `operating_cost/`; `vallcoe/` and
  `battery_vallcoe/` are no longer written.
- **ESFEX runs on Julia 1.11, 1.12 and 1.13,** the versions its tests pass
  on, and juliacall installs one of them.
- **Results differ from 0.4.5.** Besides the losses, the dispatch's annual
  limits, the plan's network, the renewable targets and the reserves: a
  unit's `risk_coefficient` counts in every hour of the plan and the
  dispatch, the floor of `min_annual_increment` stops at the target, the
  master chooses the level at which a battery and a
  reservoir start and end each representative day, each dispatch window
  brings the fuel tanks back to their initial level, minimum up and down
  times last across windows, the initial RE share counts the renewables in
  service, and a fuel tank or a route is expanded only where the
  configuration says so. See *Changed* and *Fixed*. The settings
  `risk.voll`, `risk.insurance_premium_rate`, `risk.monte_carlo_samples`,
  `risk.monte_carlo_seed` and a hazard scenario's `year_of_occurrence` are
  reported as unknown keys, and the SPORES objectives `evolutionary_dist`,
  `max_tech_equity` and `max_regional_equity` are refused.

### Performance

The entries go from the newest to the oldest: each one compares with ESFEX
as the entries after it leave it, and its times were measured then.

- **The master with Gurobi runs barrier alone.** With no LP method in the
  configuration, a monolithic master went to Gurobi's own choice: barrier
  shares the threads with the simplex, and a crossover follows it. It is now
  solved by barrier without crossover, as HiGHS's masters are by its
  interior point. In a 136-node case with 8 threads, the master of 1 year
  takes 4.3 s instead of 7.4 s, that of 5 years 32 s instead of 52 s, and
  that of 10 years 89 s instead of 280 s, with the same objective (within
  2 × 10⁻⁶). On a 26-year master of 2.7 million variables barrier takes
  193 s, and Gurobi's own choice had not ended at 2,005 s. A method written
  in the configuration stands; `auto` sets none. A master that barrier does
  not decide goes to Gurobi's own choice. The solution is no longer a
  vertex: where units tie, they can share a build. See
  [Large LP Master Problems](../user-guide/solver-guide.md#large-lp-master-problems).

- **The master starts with the line limits it is likely to need.** The
  monolithic master is built without the limits of its existing AC branches,
  and each solve that finds a branch over its limit is followed by another
  whole solve, even for one line. A plan of five days a year or more is now
  preceded by the same plan with two days a year (one representative, one
  critical, without line losses). The branches over their limit there and
  the 15 most loaded after them get their limits before the first solve.
  The flows of every other branch are still checked, so the optimum is the
  same and a branch the two days miss costs a round, as before. In a
  26-year plan of a 136-node case with 266 branches, 3 of them passed
  their limit after the first solve. The plan now starts with the limits of
  16 and is solved once, with the same optimum (to 2 × 10⁻⁹ of the
  objective). With HiGHS's interior point, the three solves run side by
  side, that one takes 1,120 s, against 923 and 1,043 s for the two before;
  the plan of two days takes 248 s. With Gurobi it takes 461 work units
  instead of 626. A plan none of whose branches passes a limit takes longer,
  by the plan of two days and the limits written. In a three-year plan of
  another case, with 389 branches and quadratic line losses, the plan
  starts with the limits of 41 branches, two more pass theirs, and the
  first linearisation of the losses takes two solves instead of three; the
  whole plan, with the eight solves that follow, takes about as long as
  before (205 work units instead of 211, and 8 s for the two days). A round of the retirement by net present
  value starts with the limits of the plan before it. See
  [Line limits of the master, on demand](../formulation/dc-power-flow.md#line-limits-of-the-master-on-demand).

- **A run starts sooner.** In a 136-node case with 32 generators, 9
  batteries and 2-hour steps, a run from its start to the end of its first
  dispatch window (a plan of one year, the schedule of a year and one
  window) takes 38 s instead of 105 s with Gurobi in the dispatch and
  Julia 1.13, and 59 s instead of 122 s with HiGHS. With Julia 1.11 it takes
  41 s instead of 78 s, and 60 s instead of 92 s. The results are the same.
    - Julia 1.13 compiled for 57 s of such a run, and Julia 1.11 for 25 s,
      although ESFEX is a compiled package. PythonCall, loaded before ESFEX, and SCS, loaded after it,
      made Julia discard part of ESFEX's compiled code, and neither the
      conversions between Python and Julia nor the code for Gurobi were in
      it. Two extensions of the Julia package now hold them, compiled while
      a small case is planned and dispatched from Python and an example is
      solved with Gurobi. Julia compiles for less than 3 s of the run. They
      are compiled once, like the package: 35 s and 11 s here. With Julia
      1.12 they do not help: the example case compiles for 46 s after
      PythonCall is loaded, as before. See
      [Compiled package](../api/bridge-julia-setup.md#compiled-package).
    - Every start loaded Clarabel, Ipopt, SCS, GLPK and the commercial
      solvers installed. Each is now loaded when a model asks for it.
      Starting ESFEX in Julia takes 4.0 s instead of 7.9 s.
    - The configuration is read in 1.8 s instead of 3.4 s: Python's garbage
      collector is off meanwhile.
    - The demand of a file per node is read in 1.2 s instead of 3.4 s,
      several files at once.
    - The results file is started in 0.3 s instead of 5.8 s, and takes
      2.3 MB instead of 23 MB at that point. It held the geometry of the
      18,360 fuel routes of the network, which only a run with fuel flows
      draws. `system_configuration/fuel_routes` is now written in those runs
      only.

- **The solved plan is read from the solver once.** The report of binding
  constraints asked the solver for the name, the dual and the value of one
  row after another, and the investment results and the plan's operation
  each read their variables again. The values are now read in one call and
  shared by the three, and the rows are read together for each kind of
  constraint. In a 26-year plan of a 136-node case with 3.9 million rows,
  solved with HiGHS, the report takes 5.7 s instead of 26.7, the investment
  results 0.5 s instead of 2.8 and the operation 0.3 s instead of 1.7, with
  the same numbers.

- **A dispatch window does less work around its solve.** The share of each
  variable in the window's committed steps was computed for the operating
  budget and again for the results, and the operating budget and the growth
  cap of the renewable share each read the whole objective and set it again
  to add one or two terms. Now that share is computed once, a linear
  objective gains the new terms where the model holds it, and the cap's
  energy is valued with the solution already read. With Gurobi, a solution
  is read in one call instead of one per variable. In a window of a
  136-node case with 45,000 variables the operating budget takes 3.4 ms
  instead of 6.9, the cap 3.8 ms instead of 10.2 and the results 16.5 ms
  instead of 28.6, with the same results to the last digit.

- **The energy behind the batteries' reserve is written when a solution
  lacks it.** Holding a battery's reserve within the energy it stores
  takes two variables and three rows per battery, bus and step, a third
  of the rows of a dispatch window of a 136-node case, and few steps
  need them. An economic dispatch window now counts the batteries'
  reserve by their free power, solves, and checks with the solution
  whether they store the energy the reserve needs. For each reserve row
  that lacks it, the variables and rows of its batteries go into the model
  and the row is written again beside the first one; the solver goes on
  from its last basis. The optimum is that of the model with every row. In
  a 136-node case with 32 generators, 9 batteries and 2-hour steps, 90
  dispatch windows of a year took 308 s with Gurobi with every row and take
  252 s. With HiGHS two of those windows took 246 and 85 s and take 3.8 and
  4.2 s. Unit commitment, the AC formulations and the master problem write
  every row with the model: in unit commitment, three windows took 15.1 s on
  average with a second MIP and 12.3 s with every row.
  `PowerSystemAdapter.write_lp` writes every row into the model before the
  file. See
  [Stored energy behind the reserve, on demand](../formulation/operational-dispatch.md#stored-energy-behind-the-reserve-on-demand).

- **A run loads ESFEX's Julia code compiled.** Every start included the
  Julia module from its source files, and Julia compiled again all that
  the run used. In a 136-node case with 32 generators, 9 batteries and
  2-hour steps, a run from its start to the end of its third dispatch
  window (a plan of three years, the schedule of a year and three windows)
  took 182 s, of which Julia compiled 1,438 methods for 111 s. The Julia
  code is now loaded as the package it is (`using ESFEX`), whose compiled
  code Julia keeps in its depot. The package holds an example case (three
  buses in a ring, a gas, a solar and a reservoir unit, a battery, and
  candidates of generation, storage and transfer) that is planned and
  dispatched while the package is compiled, through the calls the adapters
  make and with their argument types
  ([PrecompileTools](https://julialang.github.io/PrecompileTools.jl/stable/)),
  as GenX compiles an example case into its package; the code of those
  calls is in the cache. The same run takes 87 s, of which Julia compiles
  for 22 s; with HiGHS in the dispatch, 104 s instead of 202 s. Loading the
  module takes 2.6 s instead of 10.7 s, and loading it in a worker process
  of Benders by day 3 s instead of 13 s. Of the 679 methods the run still
  compiles, 321 are conversions between Python and Julia, which the
  package does not hold, and 67 the code of Gurobi, which is not one of
  its dependencies. Julia compiles the package the first time it is loaded
  and again when one of its source files changes, as after an update: 85 s
  here, and about 100 MB in the depot. A message says so when it starts,
  and [`esfex precompile`](../user-guide/cli.md#esfex-precompile) does it
  ahead of a run. See
  [Compiled package](../api/bridge-julia-setup.md#compiled-package).

- **A solved dispatch window is read from the solver once.** The solution
  of a window was read one number at a time: `value(x)` asks the solver
  through JuMP and MathOptInterface, with their checks on every call (0.8 μs
  a value with Gurobi), and a variable with a cost was asked again for the
  objective of the window's committed steps and again for the cost
  breakdown, each of which also looked its share of those steps up in a
  dictionary that hashed the variable. `extract_solution` now reads every
  value in one call (`SolvedValues`) and looks it up by the variable's
  index, and the share of each variable in the committed steps is kept by
  that index too (`ByVariable`). The duals of the balance rows come in one
  call (`row_duals`); the objective over the committed steps is valued from
  the terms the solver interface holds (`committed_objective`), without the
  JuMP expression of them; battery spillage is read at the battery's buses;
  and the flows of the lines and of the bus pairs cross to Python as one
  matrix each, not a vector at a time. In a 136-node case with 2-hour steps
  (a window of 23,367 variables and 15,015 rows, solved by Gurobi), reading
  a window's solution takes 28 ms instead of 95 ms, and the 365 readings of
  a year 16 s instead of 41 s, the two codes run side by side. With a
  deterministic solver method (dual simplex) the year's results of the two
  codes are the same in all 822 datasets of the results file, the clock
  time of two logged warnings apart.

- **A dispatch window converts only what the window changes.** Every
  rolling window converted the whole system again: each unit's
  configuration was built again with the year's capacities, its vectors
  were laid out on the buses and sent to Julia, and the network with them,
  all the same in every window of a year. A run now keeps what an input
  holds that does not depend on the window (`StaticConversions`): a unit's
  Julia struct and the network are converted once, and a window adds its
  availability and inflow profiles to a struct that shares the unit's
  vectors. A result is used again only while everything it was computed
  from equals, by value, what it was computed from the first time: a unit
  edited in place, another year's capacities or a fuel price that has
  grown convert again. At a time step of several hours a window also
  averaged every unit's whole profile to that step to take its own rows;
  it now averages its own hours. In a 136-node case with 32 generators, 9
  batteries and 2-hour steps a window's input takes 13 ms instead of 84 to
  90 ms, built both ways in turn in the same run for two of its years (the
  schedule of each year and its 364 windows); the 730 inputs are equal
  field by field. In a run of one year the 365 inputs take 6.2 s instead
  of 28.7 s. The windows of a run share those structs, so a dispatch model
  must not write to its input: the test suite compares the dispatch inputs
  its tests build with a copy taken when each was built. See
  [`_create_input`](../api/bridge-adapters.md#_create_input).

- **The master writes a line's limits when a flow passes them.** A master
  problem had two limit rows per branch (lines and transformers) and step
  of every day of its years, and in a network with transfer capacity to
  spare none of them holds a flow back. The monolithic master is now built
  without the limits of its existing AC branches in service, whose flows
  Kirchhoff's voltage law sets from the injections. Each solve checks the
  flows of its solution against them, writes the limits of the branches
  that pass one, for all their steps, and solves again until no flow does,
  as PowerModels' `solve_opf_branch_power_cuts!` and as the SCOPF's
  contingencies here. The optimum is that of the model with every limit: a
  limit left out holds at the solution. Candidate corridors, DC lines and
  branches out of service keep their limits from the start, and the
  dispatch and the Benders decomposition write every limit as before. In a
  26-year plan of a 136-node case with 266 branches, none of which reaches
  its limit, the model has 3.64 million rows instead of 4.97 million,
  HiGHS's interior point solves it in 733 s instead of 2,185 s and the run
  takes 928 s instead of 2,400 s, with the same optimum (to 6 × 10⁻⁹ of
  the objective); over the horizon the output of each new technology
  differs by less than 0.07 %, and the days' operation is another one of
  the same cost. With every line rating of that case cut to a quarter, 33
  of the 266 branches get their limits in three solves, with the optimum
  of the model with every limit (to 6 × 10⁻¹⁰), and the three solves take
  about as long as the one solve of that model: the time is saved where
  the network does not limit. Each round is a whole solve, with one line
  in the log and on the basic console, and `solver.time_limit` applies to
  each. The binding report lists the `line_capacity` family when the model
  holds line limits. A file of the master (`ESFEX_MASTER_DEBUG_LP=1`,
  `MasterProblemAdapter.write_lp`) holds every limit: writing it puts them
  all into the model, which is then solved with them. See
  [Line limits of the master, on demand](../formulation/dc-power-flow.md#line-limits-of-the-master-on-demand).

- **In the dispatch a limit on one variable is its bound, and a ramp that
  limits nothing has no row.** A limit whose right-hand side holds no
  variable was a row of the model: a generator's output under its rating ×
  availability, load shed under the demand, a battery's power and levels,
  a reservoir's levels, a line's flow under its rating, and the like for
  pumps, electric vehicles, electrolyzers, cost-curve segments and the fuel
  chain. In a dispatch model each is now the bound of its variable, which
  a solver holds at no cost, and an LP file shows it in its bounds section.
  A ramp limit that covers the whole rating in one step (`ramp × Δt ≥ 1`:
  with 2-hour steps, every unit that crosses its range in two hours or
  less) follows from the capacity limit and is no longer written there. A
  48-hour window of a 136-node case with 2-hour steps has 15,012 rows
  instead of 45,636, and the schedule of its year 228,510 instead of
  693,876. Built both ways from the same input, the year's schedule and 26
  of its windows have the same optimum (to 4 × 10⁻¹³ of the objective).
  The 364 rolling windows of that year take 224 s instead of 284 s. A
  window with several solutions of the same cost may hand another one to
  the next window, so a year's totals can move a little: in that year, the
  cost by 2.6 × 10⁻⁵ and the load shed not at all. The master's models
  keep these limits as rows.

- **A dispatch window's input is prepared in a third of the time.** For
  every Julia function or type it needed, the bridge evaluated the name as
  code again: about 2,000 evaluations per rolling window of a 136-node
  case, 0.1 ms each, more than everything else the input needs. The state
  a window inherits from the one before (output, reservoir level and
  battery charge of every unit at every bus) crossed to Julia one number at
  a time, 17,000 calls per window of that case. Each name is now evaluated
  once per run and each of those matrices crosses in one call. The 364
  rolling windows of one year of that case, with 2-hour steps, take 284 s
  instead of 387 s (a window's input 0.08 s instead of 0.27 s); every
  result is identical.

- **Projects are read and written with libyaml.** PyYAML's own parser and
  emitter, in Python, took minutes on the `config.yaml` of a large network,
  and every Grid Builder step reads and writes it several times. Exporting
  a project of two systems with 4,126 buses (a file of 27 MB) went from
  742 s to 245 s, with the same content. The Studio's open, save and
  export, `load_config` and the sensitivity runs use it too. In the file,
  only long names with non-Latin characters break their lines elsewhere.

- **The SCOPF adds only the line-outage limits in use.** With
  `n1_security.scopf_enabled`, every pair of lines and hour had two rows in
  the model, almost all of them slack: 3.4 million in a 48 h window of one
  case. The window is now solved without them, the flows after every outage
  are computed from the solution, the limits it passes are added, and it is
  solved again until none is passed, as PowerModelsSecurityConstrained does.
  The optimum is that of the model with every limit, with the same prices.
  That window (unit commitment) ends with 41 outage limits and 127,572 rows
  instead of 3,382,411, with the same objective. In 12 h economic dispatch
  windows the solve with HiGHS went from 105-110 s to 0.4-0.7 s.

- **The SDP relaxation (`acopf_sdp`) is written clique by clique.** Each
  step had one semidefinite matrix over all the buses, with a variable for
  every pair of them: 30 buses took 46 s for one hour, and a 48 h window of
  a 136-bus case needed more than 20 GB. The matrix is now asked to be
  semidefinite over the cliques of a chordal extension of the network (Jabr
  2012; Molzahn et al. 2013), which has the same optimum, and each clique is
  written in one voltage and the currents of its branches, because the
  products of nearby voltages make a nearly singular matrix. That window
  solves in 320 to 415 s with 2.5 GB, and one hour of a synthetic network of
  1,000 buses in 2 s. Branches in parallel share one voltage product. The
  warning above 30 buses is gone.

- **A Geofabrik extract is read in seconds.** The Grid Builder took every
  node, way and relation of the extract through Python to keep one in
  several hundred. pyosmium now filters them in C++ by the tags that the
  selected element types read, fuel sites and roads included, and keeps the
  location of the nodes those ways use, not of all. An extract of 295 MB
  went from 285 s to 12 s, and from 438 s to 40 s with fuel infrastructure
  and roads, with the same features. One of 2.6 GB takes 104 s and 2.6 GB of
  memory.

- **GEM's workbook is downloaded and read once.** Every fetch with the GEM
  source downloaded the workbook and read its 142,202 rows again, over a
  minute. The table is now kept under `data/gem` of the ESFEX data directory
  and used for 30 days, as the Geofabrik extracts are; the plants of a
  country take 2 s from it.

- **The mid-term reservoir schedule is a linear program in the AC-OPF modes
  too.** The year's run that plans the reservoirs before the rolling windows
  took the formulation of the windows, so with `acopf_*` it was an AC-OPF of
  365 daily steps: 698 s in one case with Polar and 206 s with SOC, and with
  SDP it ran out of memory. It now uses the DC flow, as Dispa-SET's mid-term
  scheduling uses trade limits; in the same case it takes about two minutes
  from the Polar and the SDP configuration, with the same schedule from
  both. When the configured solver is one that only the AC formulations take
  (`ipopt`, `clarabel`, `scs`), HiGHS solves this run. The windows keep
  their formulation and follow the schedule as before.

- **The exact AC-OPF starts from the DC dispatch.** Ipopt takes 0 for every
  variable without a start value, so a tank or reservoir that opens the
  window with stock left that much error in its first balance, and most of
  the iterations went into closing it. Before a Polar or Rectangular solve,
  HiGHS now solves the same window with lossless DC flows, and Ipopt starts
  from that dispatch, with the DC angles; rows with one variable go to Ipopt
  as bounds. The constraints and the objective are the same. In a year of
  one case the first 48 h window went from 1,474 s to 93 s and the mid-term
  reservoir schedule from 5,758 s to 698 s.

- **MGA and SPORES alternatives are solved by HiGHS's dual simplex when the
  configuration sets no LP method.** HiGHS's interior points stalled on the
  alternatives' objectives ("no progress", a feasible point 15 % above the
  optimum), and the fallback reached the simplex after about 5 minutes per
  alternative. On a two-year master (2 % slack) the MGA run with 3
  alternatives took 10.1 minutes instead of 27.3 and the SPORES run with 4
  alternatives 23.6 minutes instead of 22.7, with the same objective values.
  The cost-optimal plan keeps the interior point, and a method set in the
  configuration is kept for the alternatives.

- **The Grid Builder ties a substation's voltage levels without measuring
  every pair of a node's buses.** The step that adds the transformer
  between co-located voltage levels measured the distance between every
  two buses of a node, twice since 0.4.5 added the same-site rule, so a
  node of k buses cost k² distances. A KD-tree over the buses' points on
  the sphere (scipy's `cKDTree`, which the builder already uses to merge
  coincident buses) now finds the pairs within the radius, and each is
  decided by the same distance as before: the same transformers are added.
  A build of 8000 substations and lines in 200 nodes went from 5.0 s to
  1.9 s (3.3 s in 0.4.0).

- **The master's annual budget is written in M$ and its RE growth cap in
  GWh.** In dollars, one budget row per year held the overnight cost of a
  build (up to ~10⁷ $/MW) beside every day variable that spends, against a
  budget of ~10⁹ $, and the growth cap held two years of day variables
  against a right side of ~10⁶ MWh. HiGHS's interior point (HiPO) stalled on
  them. Now the year's operating money (`budget_op_y{y}`, with
  `budget_scope: total`) and the year's renewable generation
  (`re_cap_energy_s{s}_y{y}`) are variables of their own, each defined by
  one row, and the budget and the cap work on them, with their slacks in M$
  and GWh at the same price per $ and per MWh. The optimum is the same. On a
  three-year master of 136 buses (a 3.2 G$ budget with `budget_scope:
  total`, a 10 % growth cap) HiPO stalled and HiGHS finished with IPX in
  1,094 s; now HiPO converges by itself in 84 iterations (264 s), to the
  same objective and the same duals of the budget (9.15 $/$) and of the cap
  (3,559 $/MWh). Reports still give the slacks in $ and MWh and the duals in
  $/$ and $/MWh.

### Added

- **Renewable targets by year.** `target_re_penetration_by_year` names the
  calendar years that have a renewable target and its share, as
  `{2030: 0.4, 2050: 1.0}`, in place of `target_re_penetration` in the last
  planned year. In the Studio's system settings it is the table Targets by
  Year. The OSeMOSYS importer writes there each year's
  `REMinProductionTarget`; it kept only the last year's. The run warns when
  none of the named years is planned.

- **Each reserve of a system has its switch.** Two settings of the
  system, in the YAML and in the Studio's system settings:
  `operating_reserve` (Operating Reserve), on by default, and
  `planning_reserve` (Planning Reserve), off by default (see Changed).
  With `operating_reserve: false` no node of the system
  requires static or dynamic reserve, in the dispatch and in the master's
  days. With `planning_reserve: false` the master has no capacity adequacy
  rule (firm capacity for each node's peak × `reserve_margin`): no row and
  no shortfall variable; its representative and critical days still serve
  the demand. The adequacy rule could not be switched off before, and the
  operating reserve only by setting every requirement to zero. A run that
  solves several systems together takes both from its first system, as it
  takes `reserve_margin`.

- **The generator form declares whether a unit holds reserve.** The Studio
  had the "Provides reserves" check box only in the battery form; a
  generator's `reservable` could be changed only in the YAML. The generator
  form has the box now, also with several generators selected.

- **The technology form declares whether what the master builds holds
  reserve.** The `reservable` of a candidate technology or battery
  technology could be changed only in the YAML. The form has the "Provides
  reserves" box now, for the entries the master can build.

- **The price of going over the annual budget is a penalty of the case.**
  `penalties.investment_budget_violation` ($ per $ over
  `max_annual_investment`, 10 by default, as before) was a constant in the
  code. A plan goes over the budget where a $ spent earlier saves more than
  this price, for example in unserved energy: raise it to hold the budget.
  The Studio has it with the other penalties, and a merged master takes the
  highest of its systems'.

- **ERA5 without an account, as a weather source of its own.** The wind and
  solar profiles take `era5` (ERA5 served by Open-Meteo) beside
  `open_meteo`, `nasa_power` and `era5_atlite`, in the command, the
  availability dialog and the Wind and Solar PV wizards. `open_meteo` is
  Open-Meteo's best match: ERA5 up to 2016 and ECMWF IFS from 2017. It was
  labelled ERA5 in the Studio; the labels now say what each source is. At
  two sites, the mean wind capacity factor of 2022 is 0.22 and 0.17 with
  `open_meteo`, and 0.19 and 0.09 with `era5`.

- **An observed capacity factor corrects the wind of every source.**
  `--annual-cf` and the *Observed CF* column refused ERA5 from Copernicus.

- **Limits on the flow of a group of lines (`transmission_interfaces`).**
  Every line had its own rating only, so the exchange between two areas was
  the sum of the ratings of the lines that join them, which can be several
  times what the operator allows. A group names its lines and transformers
  with the direction in which each one counts, and has a limit in its
  direction and one in the opposite direction; a group of one line limits
  that line by direction. The limits hold in the master, in the dispatch and
  in the AC-OPF modes, and what the master builds on the group's lines raises
  them by as much. In the Studio they are in Edit → Group Limits…. The
  Benders master stops with an error when a system has them.

- **Existing units can enter service after the first year
  (`in_service_year`).** An existing generator or battery had only its age at
  the start, so a plant under construction was in service from the first year
  or had to be put behind an outage window, paying its fixed O&M and growing
  old before it existed. `in_service_year` gives the calendar year per node:
  before it the unit has no output, no firm capacity, no fixed O&M and no
  stored energy, in the master and in the dispatch, and from it its age
  counts from the year. Its investment is not charged. It is a field of the
  generator and battery forms of the Studio, and the Grid Builder fills it
  for a plant whose commissioning year is still to come. The Benders master
  does not model it and stops with an error. A project without the field
  runs as before.

- **What the master builds can take years to build (`lead_time`).** It was in
  service in the year it was decided, and its whole cost fell in that year's
  budget. `lead_time` is the construction time in whole years of a
  technology, a battery technology, an AC/DC or frequency converter, an
  electrolyzer, an inter-system link and a fuel's storage and routes
  (`fuel_infrastructure`); lines take the longer
  `nodes.transference_lead_time` of their two ends, and a reservoir expansion
  its generator's `reservoir_lead_time`. A build enters service that many
  years after the decision, never before the run's first year + `lead_time`;
  its cost is spent in equal parts over the construction years, in the annual
  budget and in the yearly investment of the reports; and the annuities
  include the interest of those years at the discount rate. The log gives the
  first year each one can enter and warns of one that cannot be finished
  within the run, and the plan report lists what is under construction. It is
  a field of the Studio's forms, except for the fuel infrastructure. In a
  myopic run the year it enters service chooses it, and pays for it with what
  the years of its construction left of their budgets. The Benders master
  does not model it and stops with an error. With the default, 0, the master
  is the same as before.

- **The Grid Builder's region step offers a country.** Besides drawing a
  polygon or applying a GeoAsset, a searchable list of Natural Earth's
  countries, in the language of the Studio, sets the study area with the
  rule of `esfex grid fetch --country`: the outline of the country and its
  waters, so the plants on the shore and at sea are kept. A drawn or
  imported polygon stays exact. The region that `--country` keeps in a
  project is chosen again as a country when it is applied as the domain.
  `esfex.api.grid.countries` returns the list.

- **A battery can be left out of the link between TSAM periods.**
  `inter_period_linking` on a battery and on a battery technology (default
  `true`, as every battery was) acts when `use_tsam` and
  `tsam_inter_period_linking` are on: `false` closes each of its periods on
  itself, at a level the master chooses, while the others stay linked. On
  synthetic systems with three battery technologies, linking all of them
  made the master take 4 to 5 times longer to solve with HiGHS than
  linking none, and linking only the one of 24 to 500 hours about twice as
  long, with the same plan (energy built within 0.1 %, cost within
  0.02 %). In the Studio, **Link across periods** in the battery form and
  in the technology form of an entry of `battery_technologies`.

- **The Grid Builder places the frequency converter stations of the bundled
  infrastructure database.** A back-to-back station has no DC line in
  OpenStreetMap, so a build gave it no converter, as PyPSA-Eur and
  PyPSA-Earth give it none: a network with a 50 Hz and a 60 Hz part came out
  without the three stations that join them. A station in service of the
  database that lies at buses of the network, joins two frequencies and has
  one rated power in its sources now gets a frequency converter of that
  power between its two sides. On each side that is the bus of the side's
  frequency whose voltage is closest to the one the database states, among
  the buses with a line, a transformer or a unit on them within the station
  merge radius or, when the station has none of that frequency, within 5 km.
  That network now gets its three stations, of 600, 300 and 300 MW: one has
  its 60 Hz side at the switching station 1.1 km away, where its 60 Hz lines
  end, and one joins 275 kV at 60 Hz and 154 kV at 50 Hz. A station between
  two networks of one frequency is not placed, because the data do not say
  which lines and transformers belong to each side (at Châteauguay the line
  to New York is drawn into the 735 kV yard of Québec's network): the build
  report names it with its rating and the buses at it, to be added by hand,
  as it names a station whose sources state more than one rating. Builds
  around Miles City and Châteauguay name their stations and have the same
  buses, lines and transformers as before. `registered_stations()` of
  `esfex.utils.infrastructure_register` reads the stations.

### Changed

- **A system linked to others counts its net imports in its renewable
  share.** The renewable target of each system asked for a share of the
  system's own generation, so importing brought it closer to the target,
  whatever the import was made from. The plan (Benders included) and the
  dispatch now ask for a share of its generation plus what it imports from
  the other systems less what it exports to them, as in the renewable share
  of electricity Eurostat reports, and the share reported per system is
  measured the same way. In a one-year plan of two systems with 231 nodes
  joined by a 2,000 MW link, one of them with a 59 % target, that system
  imported about 2 TWh to meet it; it now exports 17.5 TWh and meets it with
  its own renewables, in the same time (349 and 352 s). At 100 %, a system
  may burn fossil fuel up to what it exports, and one that imports more than
  it exports does not reach the target even with renewable imports. **Runs
  of systems without a link between them, or of one system, do not change.**

- **The plan uses the dispatch's network.** The master merged the buses of
  each node into one: the transformers and converters inside a node did not
  limit it, and the lines of a pair of nodes were one line. It now solves on
  the buses, lines, transformers and converters of the dispatch, with the
  same power flow, so it plans what the dispatch can deliver. Investments
  are still decided per node: a build is shared among the node's buses by
  the demand each carries. **A case whose nodes have several buses gives
  other results; one with a single bus per node gives the same.** In a
  2-year plan of two systems with 231 nodes and 606 buses, the energy not
  served falls from 371 to 55 GWh, and the flow between two grids of
  different frequency, up to 4,050 MW in the merged network, stays within
  the 2,100 MW of the converters and the DC link that join them.
  That plan, with quadratic losses, takes 1,784 s instead of 1,089 s, and
  6.2 GB of memory instead of 9.0 GB: a candidate's availability profile is
  held once for all the buses that share it.

- **New transmission is limited per pair of nodes.** The corridors between
  the buses of two nodes share the limit of their nodes
  (`transference_invest_max`). Two buses of one node joined by
  transformers have their own.

- **Custom constraints on investments name buses.** In a run of several
  systems, the bus of a `tech_investment`, `bat_tech_power_investment`,
  `bat_tech_capacity_investment` or `transfer_investment` term is the
  position in its own system's `buses`, as documented; the merge moved it
  by the nodes of the systems before it.

- **A unit's risk coefficient counts in every hour.** `risk_coefficient`
  is the share of the year a generator, a battery or what a technology
  builds is expected in service despite the natural hazards. It entered
  the plan only through the capacity adequacy rule (off by default) and
  never the dispatch. It now multiplies the unit's availability in every
  hour of the plan and of the dispatch, and with it the reserve the unit
  can hold, its curtailment, the initial renewable share and the firm
  capacity of the adequacy rule, which no longer applies it apart. It
  also multiplies the minimum output of a generator. **A case with
  coefficients below 1 gives other results; one without them gives the
  same.** In a 10-year plan of a 136-node case whose units are out of
  service for less than 1 % of the year on average, the plan's cost
  rises by 1.6 %. See
  [Risk & Resilience](../formulation/risk-resilience.md#61-hazard-aware-capacity-constraints).

- **Perfect foresight asks for the renewable target only in its years.**
  The master drew a straight line from the initial share to
  `target_re_penetration` and asked every year for its point on it, a yearly
  policy no configuration had declared, which knew nothing of what can be
  built or paid for that early. It now asks for the target in the last
  planned year, or in the years of `target_re_penetration_by_year`, and
  chooses the share of the others, within `max_annual_increment`. The
  dispatch of a year without a target has none, and the results give 0 as
  its `master_re_target`. **A perfect-foresight plan with a target gives
  another result; to ask for yearly shares, name each year.** The floor of
  `min_annual_increment` still holds every year. Myopic plans keep the line,
  now through each named year, because a one-year master does not see the
  targets ahead: with one target in the last year their path is the same as
  before. In a 26-year plan of a 136-node case with a 100 % target in the
  last year, a shortfall priced at the value of lost load and five modelled
  days a year, the line made the objective 6.4 % higher than the target in
  the last year alone, for 2.6 % less fossil generation over the horizon.

- **The minimum increment stops at the target.** The floor of
  `min_annual_increment` rose every year up to 100 %, whatever the target:
  a system at 28 % with a target of 30 % in 26 years was asked for 54 % in
  the last one with the default point a year, and paid
  `fre_penetration_loss` for what it missed. It now stops at the highest
  target of the system, and so does the path of a myopic plan. Without a
  target it still rises to 100 %. A myopic plan whose target is below its
  initial share is asked for the target; it was asked to hold the share.

- **The plan has no firm-capacity rule unless the system asks for it.** The
  master required, in every plan, firm capacity for each node's peak
  demand × `reserve_margin` (1.15 by default), on top of the capacity its
  days need. The rule is now off by default; `planning_reserve: true`
  requires it, for a plan that must meet an imposed margin. **A case that
  relied on it gives another plan until it sets `planning_reserve: true`.**
  The critical days now stand for the days of the year most like them (see
  below), so the plan sees the year's shortage without the rule. In a
  136-node case planned over 26 years, the plan with the rule at 1.15
  invested 48.4 thousand M$ and without it 39.9. In the dispatch of a year
  in which the annual budget no longer limited the plan, the rule took
  load shedding from 11.7 to 9.5 GWh for 644 M$ more a year. In an earlier
  year, limited by the budget, it took it from 258 to 137 GWh by
  overrunning that budget by 7.8 thousand M$ over the horizon instead of
  4.7; without a budget, the plan without the rule left 2 GWh. A run warns
  when a configuration sets `storage_firm_hours` or a `reserve_margin` that
  the plan does not read.
  An imported PyPSA network has the rule only with the import option
  `reserve_margin` (now empty by default; the Studio's import dialog has a
  **No margin** box), and an imported OSeMOSYS model only when it has a
  reserve margin of its own.

- **A battery holds reserve within the energy it stores.** A reservable
  battery counted as reserve all the discharge power it was not using plus
  its charge, whatever it stored: an empty battery held its full power, in
  the operating reserve and the generation N-1 of the dispatch and in the
  master's days. `reserve_duration`, the hours per node a reserve must
  last, was in the configuration, the Studio and the tutorials and reached
  no model. The reserve a battery adds by discharging must now last the
  hours of its node's `reserve_duration` (1 hour where the list is empty)
  out of the level the step's schedule leaves above the battery's minimum,
  through its discharge efficiency. The charge it can cut counts too, and
  for a duration longer than the step it needs stored energy for the hours
  past the step; charging and discharging in the same step adds no
  reserve. The master holds its candidate batteries to the same rule, on
  the energy it builds for them. `reserve_duration: 0` at a node counts
  its batteries' free power whatever they store, as before, and adds
  nothing to the model. In a 136-node case with 32 generators, 9 batteries
  and 2-hour steps, the dispatch of one year reported all its static
  reserve as held while, in its 203 steps with load shedding, at least
  170 MW of the 434 MW held on average had no stored energy behind them
  for one hour; with the rule none has, and the year reports 0.6 % of its
  requirement as not held, in 31 steps. The 26-year plan's investment changes by 0.1 %. The
  rule adds two variables and three rows per battery, bus and step. With
  all of them written, the plan goes from 3.62 to 3.83 million rows and its
  two solves from 439 to 614 s of Gurobi's interior point, a dispatch window
  from 23,576 to 34,016 rows, and the dispatch of a year from 573 to 991 s
  and, for another year, from 668 to 858 s. Economic dispatch windows now
  write them on demand (see Performance).

- **A critical day stands for the days of the year most like it.** A
  critical day of the master stood for one day of the year. The
  representative days are chosen to match the year's mean demand and
  renewable energy, so no modelled day that sheds load stood for the days
  between them and the most critical ones, and the plan valued the year's
  shortage at one day per critical day. Every day of the year is now
  compared with all the modelled days, representative and critical, on the
  steps of the two series the critical days are chosen on (demand over its
  annual mean, renewable supply over its annual mean), and each critical
  day stands for the days nearer to it than to any other modelled day,
  itself included. A critical day unlike every other day of the year still
  stands for one day. The representative days share the rest and are
  corrected as before, so the year keeps their demand and renewable
  energy. With TSAM those days leave their clusters and join the critical
  day's period, so every weight stays a count of days. In a 136-node case
  with 32 generators, 9 batteries and 2-hour steps, a 26-year plan without
  the firm-capacity margin: the three critical days stand for 4, 2 and 1
  days; the load shedding the plan sees in 2047 goes from 85 to 37 GWh and
  the one the dispatch of that year gives from 350 to 13 GWh (2035: from
  284 to 269 GWh); the overnight investment of the 26 years goes from 34.8
  to 39.9 billion $. The plan models the same days, so its size does not
  change. The log lists, with each critical day, the days it stands for.
  New: `nearest_modelled_day` (Julia) and `master_nearest_days` (bridge);
  `representative_day_weights` and `master_day_weights` take the
  `capacities` behind the profiles, and `with_critical_days` the map
  `nearest` of each day to its nearest modelled day.

- **`esfex precompile` compiles the ESFEX Julia package; the system image
  is gone.** The command built a system image of JuMP, HiGHS, Graphs and
  three standard libraries with PackageCompiler. ESFEX's own module was
  not in it, the build needed a `julia` executable on `PATH`, and its
  workload solved a random sparse linear system: a build here ended with
  `SingularException` after 176 s. The command now compiles the package
  that the runs load (see Performance), in the Julia that juliacall runs:
  the copy of the runs and the copy of a plain `julia` process, which the
  worker processes of Benders by day load, each only when it is missing or
  out of date. `--force` compiles both again. With both compiled the
  command ends in 8 s. `precompile_esfex` returns nothing and raises when
  the package does not compile, with the failing file and line.
  `build_sysimage.jl`, the image file next to the sources, the value ESFEX
  gave `PYTHON_JULIACALL_SYSIMAGE`, the `Sysimage` line of `esfex info`,
  the `julia.sysimage` field of `esfex info --json` and the Studio
  preference for an image path, which nothing read, are removed.
  PackageCompiler is no longer a dependency of the Julia project;
  PrecompileTools is. After a validation the Studio compiles the package
  in the background with the same command. A Julia project without
  `Manifest.toml`, as in a first install, has its dependencies installed
  before the package is loaded, not after a load that fails.

- **A new generator declares whether it holds reserve by its class.** Every
  generator the Grid Builder, the PyPSA and OSeMOSYS importers or the Studio
  created was written with `reservable: true`, solar and wind plants
  included. One created now declares `false` when it is a renewable with
  nothing to dispatch (sun, wind, ocean, no fuel) and `true` otherwise;
  hydro is declared reservable, and the model gives it reserve where it has
  a reservoir. No result changes: a variable renewable holds no reserve
  whatever its file says. A project keeps the values of its file.

- **The dispatch holds the plan's annual budget and the growth cap of the
  renewable share.** Both limited the master only, and the master sees a
  year through its representative and critical days: the dispatch of the
  whole year could spend more than the budget the plan had counted, and use
  more renewable energy than the cap allows.
  With `budget_scope: total`, the operating budget of each year's dispatch
  is now what the capital the plan pays that year leaves of
  `max_annual_investment`, and each $ above it costs
  `penalties.investment_budget_violation`, the master's price, so the
  dispatch goes over the budget or sheds load by the rule the plan used. A
  `max_annual_operating_cost` rules instead where it is set, at its 1000 $
  per $. A case of one node (60 MW of load, diesel at 200 $/MWh, a budget of
  10 M$, of which the plan invests 1 M$ in 50 MW of solar) burned 17.52 M$ of
  diesel and reported nothing. It now reports 8.52 M$ above the 9 M$ and
  serves the load at 10 $ per $; at 100 $ per $ it burns 9 M$ and leaves
  42,600 MWh unserved.
  In a `development` run with `max_annual_increment` below 1, the dispatch
  of each year uses at most the renewable share of demand that the dispatch
  of the year before reached plus the increment, and curtails the rest
  (RE-2 of the dispatch; the first year is measured from the initial share,
  and the year's RE target is never above the cap). The year's energy is a
  stock the windows draw from, as the water of a reservoir: the year's
  mid-term run, which gave the windows their reservoir levels and now runs
  for a year with a growth cap too, holds the cap over the whole year, and
  each window may use what is left of the year's energy less what that run
  uses in the steps after it. The run holds the year's RE target over the
  steps of each window, as the windows do. A case with 30 MW of
  solar for 60 MW of load, 80 % of it out during the first year, and 3 MW
  built, went from 15 % to 55 % in its second year with a cap of 10 points;
  it now reaches 15 %, 25 % and 35 %, in perfect foresight and in myopic
  mode. A year whose renewables cannot reach its cap is dispatched as
  without it, storage included: eight days of sun and storage that reach
  62.5 % of the demand have the same days under a cap of 70 %, and under
  one of 50 % they use that energy in full and shed no load.
  The log gives each year's operating budget, cap and share reached,
  and the results file keeps them (`operating_budget`, `re_growth_cap`,
  `re_growth_cap_anchor`, `re_demand_share`, and `re_growth_cap_cost` in the
  cost breakdown).
  A two-year run of a 136-bus case (2 h steps, windows of 48 h with 24 h of
  look-ahead, Gurobi) took 22.1 minutes, against 23.0 before. Its first
  year, with 1,797.8 M$ left of the budget and 100 $ per $ above it, had
  spent 18.9 M$ more; it now spends the 1,797.8 M$ and leaves 6.19 TWh
  unserved instead of 6.12 TWh (the master's representative days:
  6.43 TWh). The year's operating budget reaches the windows through the
  mid-term run as well (next entry). The renewables of its second year do
  not reach the cap (14.72 % of demand, cap 14.75 %), and none of their
  energy is curtailed.

- **The windows take the year's operating budget from its mid-term run.**
  The operating budget of a dispatch year (`max_annual_operating_cost`, or
  what the plan's investment leaves of `max_annual_investment` with
  `budget_scope: total`) was shared among the rolling windows by their
  demand. A window could not take from the ones after it, so months that
  needed more fuel than their share shed load while later months left
  money unspent. The year's mid-term run, which gave the windows their
  reservoir levels and the energy of the RE growth cap, now holds the
  budget over the whole year too, and runs for a year with a budget. Each
  window may spend what is left of the budget less what that run spends
  after it. Shared by demand, the first year of the 136-bus case above
  (22.9 TWh of demand, a budget of 1,797.8 M$ where the year without it
  spends 1,816.7 M$) left 50.9 M$ unspent and 6.47 TWh unserved; it now
  spends the budget and leaves 6.19 TWh unserved, as the year solved as
  one program on daily steps (6.12 TWh without a budget). With a budget
  of 1,200 M$, spent in full either way, it left 10.48 TWh unserved and
  now 10.46 TWh, as the year solved as one program on the dispatch's 2 h
  steps. In a year whose budget does not bind the dispatch is the same
  (the second year of the first run: 1.2947 TWh unserved against 1.2948).
  With the fuel supply chain on (`enable_primary_energy`), which the
  mid-term run does not have, the windows still share the budget by demand
  ([COST-1](../formulation/operational-dispatch.md#annual-operating-budget)).

- **The year's mid-term run holds the RE target as the windows do.** The
  run that schedules the reservoirs of a year had one RE target row over
  the whole year, while each rolling window holds the target over its own
  steps. It now has a row over the steps of each window, look-ahead
  included, each with its own shortfall, so the reservoir levels the
  windows follow are those of a year operated under the windows' rows. In
  the two-year run of the 136-bus case above, which has reservoirs, the
  first year's cost differs by less than one part in a million.

- **Benders decomposes the master by day, and solves the days in several
  processes.** `solver_method: benders` had one subproblem per year, with
  all its days, solved one after another. Each modelled day of each year is
  now a subproblem of its own, the monolithic master's block of that day,
  and the master shares the year's rows (RE target, growth cap, curtailment
  limit, CO2 budget) out among its days, as the Benders decomposition of
  GenX does (Pecci and Jenkins 2025). The days are built once and solved at
  a point inside a level set of the master. They are feasible at every plan,
  because what a plan cannot meet is priced as in the monolithic master:
  there are no feasibility cuts, and curtailment above the annual limit is
  priced under Benders too, where it was a hard constraint.
  `master_problem.benders_processes` (Studio: **Processes**) says how many
  processes solve the days at the same time: 0, the default, as many as the
  machine has CPU threads and at most one per day; 1, none besides the run's
  own. ESFEX starts them and ends them with the run, and the plan does not
  depend on their number: the test cases give the same cost with one, two
  and three processes. Each process loads ESFEX and holds its days, about 1
  GB on a small case, and starting two or three of them took about 80 s, so
  a small case is solved sooner with one. A five-year master of 136 nodes
  (four representative and two critical days a year) converges in 15
  iterations, 0.0003 % above the monolithic master's cost; with four
  processes the run took 529 s and 6.7 GB, against 251 s and 3.0 GB with the
  monolithic master. Over 25 years (150 days) it converges in 16 iterations,
  0.0005 % above the monolithic master's cost; with 16 processes (HiGHS,
  four threads each) the run took 798 s and 28.3 GB, against 894 s and 10.5
  GB with the monolithic master. These times are from before the
  monolithic master took its line limits on demand (see Performance). From
  the call to the first iteration the
  runs of 2, 5 and 25 years took 258, 294 and 321 s, the start of their 2, 4
  and 16 processes included. The cuts are `benders_cut_y{y}_d{d}_iter{k}` on
  `theta_y{y}_d{d}`; the master's operating bound and the rows
  `benders_feas_*` and `max_curt_*` no longer exist. In Julia,
  `run_benders_decomposition` takes `processes` and no longer
  `use_representative_days`, which it did not read.

- **The LCOE of the results is a levelised cost, and the VALLCOE is gone.**
  `lcoe/` in the results file was an hourly operating cost without
  investment, and `battery_lcoe/` charged the energy bought twice for its
  losses. Now `lcoe/{generator}` and `battery_lcoe/{battery}` hold one
  figure per node and year: the investment annuities that the master charges
  (the technology's lifetime, the run's discount rate, the interest of the
  construction time), operation, maintenance, fuel, starts and the energy
  bought to charge or to pump, over the energy delivered. NaN where nothing
  is delivered. The units of the configuration carry no investment, as what
  they cost was spent before the run. The hourly figures of the generators
  stay in the file under their name, `operating_cost/{generator}`.
  `vallcoe/` and `battery_vallcoe/`, which applied fixed weights to the
  hourly operating cost, are no longer written, and the VALCOE is gone from
  the financial analysis and the Studio. In one case, the solar PV built
  costs 51.4 $/MWh in 2040 (`lcoe/` read 8.0) and the wind 64.8 (7.4).
  **Scripts that read `lcoe/` by hour have to read `operating_cost/`.** The
  file records the technologies' `lifetime` and the run's `discount_rate`.

- **Risk settings that nothing read are gone.** `risk.voll` (a value of
  lost load per sector), `risk.insurance_premium_rate`,
  `risk.monte_carlo_samples`, `risk.monte_carlo_seed` and a hazard
  scenario's `year_of_occurrence` were in the schema, in the Studio's
  Global Settings and in the documentation, and no calculation used them:
  unserved demand is priced by `penalties.loss_of_load`, by sector with
  `criticality_penalties`. A file that still has them loads, with a warning
  that names them as unknown keys, and the Studio no longer writes them.

- **The financial analysis' LCOE takes annuities instead of the whole
  investment.** Each technology, the system and the new investment paid the
  full cost of plants that outlive the horizon. They pay the annuity of the
  years in service now, also the interest of the construction time and, for
  batteries and pumping, the energy bought at the node's prices, which the
  LCOE did not count. In the same case, at 5 %, the solar PV goes from 130
  to 53 $/MWh, the wind from 256 to 65 and the system from 109 to 93; the
  batteries from 168 to 571, because they buy at prices above 1,000 $/MWh in
  the years with scarcity. `TechnologyFinancials.annual_lcoe` gives the LCOE
  of each year. For files that do not record lifetimes, pass
  `lifetimes={technology name: years}`; without them the LCOE of what the
  master built is NaN, with a warning.

- **Line losses are quadratic by default, `loss_model: quadratic`.** Each
  line loses `r·F²` of its flow: the model is solved without losses, then
  with the losses linearised at the flows just found (Eldridge, O'Neill and
  Castillo, 2016). The solves go on until the losses are within 0.5 % of
  those of the flows and, as Xpress SLP does with active step bounds, no
  flow is at its step limit or the costs of the last five solves lie within
  0.01 % of their mean (for a unit commitment window, within the gap of its
  solves where that is wider). This replaces the piecewise-linear losses
  with their repair, which solved again, up to 8 rounds, the hours whose
  lines lost more than their flows. Dispatch windows of 48 h take 6 to 9
  solves: 4-5 s each in a case of 137 nodes that took 16-19 s, 6-11 s in a
  second case that took 12-13 s and 2-4 s in a third that took 4-5 s. With
  HiGHS, windows of one case take 58-60 s where Gurobi takes 4.3-4.7 s. In
  18 windows of two cases the cost ends within 0.003 % of that of 14 solves,
  and the lines lose within 0.07 % of what their flows do. The losses are in
  the bus balances, with no variable or row of their own, and the nodal
  prices include the marginal losses.

- **`loss_model: pwl` is PyPSA's piecewise-linear model, one solve and no
  correction.** One loss variable per line above the secants of `r·F²`,
  where there were up to 40 segment variables. A line can lose more than
  its flow does where that saves cost; the log says by how much above 1 %.
  A case that sets `pwl` no longer has those losses repaired: remove the
  line, or set `quadratic`, for losses that follow the flows. The results
  file has `dispatch_line_loss_excess`, `master_line_loss_excess` and the
  solves (`*_line_loss_solves`, `*_line_loss_windows`) in place of the
  attributes `*_loss_repair_*`, and `esfex.api.summary` gives
  `dispatch_excess` and `master_excess` in place of `loss_repair`.

- **The master's debug LP holds the losses of the plan.** With quadratic
  losses `ESFEX_MASTER_DEBUG_LP=1` writes the last LP of the solve, whose
  optimum is the plan, and the LP-level sensitivity analysis starts from it.

- **The solar and wind resource models are solarex's and windrex's.** ESFEX
  held its own panel model and its own copies of both regional analyses,
  which had drifted from the packages. The panel model moved to solarex,
  the wizards run the packages' analyses, and the copies are gone. The
  panel gives the same factors, and the wind map the same cells, capacity
  factors, scores and zones, on simulated weather. ESFEX needs solarex and
  windrex 0.3.0 or later; atlite comes with them.
  `esfex.plugins.availability_generator.solar_panel`,
  `esfex.visualization.workflows.wind_analysis` and `solar_pv_analysis` no
  longer exist: use `solarex.core.panel`, `windrex` and `solarex`.

- **A fuel tank or a route is expanded only where the configuration says
  so.** Without an investment cost and without a limit, the master could
  double every tank and add half its capacity to every route at no cost. Such
  a tank or route now stays as it is, as the other technologies do. Cases
  that relied on the free expansion get other results. With a cost and no
  limit the limits are the ones they were, 1.0 and 0.5 times the capacity.

- **Solar profiles are those of a tilted panel.** With Open-Meteo and NASA
  POWER the tilt, the azimuth and the tracking of the panel had no effect:
  the capacity factor was the one of a horizontal panel. The radiation is
  now taken to the plane of the panel, which by default faces the equator
  with the tilt of atlite's `latitude_optimal` rule (0.87 · |latitude| up to
  25°, 0.76 · |latitude| + 0.31° up to 50°, 40° above). At a site at 34.7°
  N, in 2023, the annual capacity factor goes from 0.173 to 0.194. The Grid
  Builder, the `availability_generator` plugin and the Solar PV workflow use
  the same panel. The angles a tracking mode does not use are disabled in
  the dialogs and refused by the command. Profiles already in a project do
  not change.

- **ESFEX says which Julia versions it runs on: 1.11, 1.12 and 1.13.**
  `esfex/juliapkg.json` gives juliacall that range, those the tests pass
  on. Without it juliacall installed the newest Julia whatever ESFEX had
  been tested with. The documentation asked for 1.9 or later, but the
  Julia dependencies do not install on 1.10. An environment that already
  works resolves its Julia again the first time, and with juliaup that
  installs the newest of the three.

- **The MCP server's `grid_export` is a job, as the other Grid Builder
  steps.** It waited for the command and gave a `timeout` error after
  600 s, although the export went on to write its file on a large project.
  It now returns an `esfex.job/1` document at once, and `job_status` gives
  the `esfex.grid-export/1` document when it ends.

- **A node delivers its demand at every one of its substations.** The
  delivery points of a node, which decide the places whose demand the
  forecast gives it, were only the substations that end a transformer in the
  network. In a network built from 110 kV up most substations have their
  transformer to distribution below that voltage, so a node of a large city
  with 60 of them kept 1. Each substation now delivers at the lowest voltage
  the network has there, as in PyPSA-Eur and PyPSA-Earth (`substation_lv`),
  and the split of a node's demand among its buses follows the same rule.
  The minimum voltage of the build now hardly moves demand among nodes: with
  and without it, 0.3 % of the people of one country change node (110 kV;
  11.5 % before) and 5.6 % of those of another (187 kV; 17.1 % before). In a
  network reduced to one bus per node and voltage level, the buses that take
  the demand are the same as before; the delivery points come from a new
  build.

- **HVDC links take their rated power from the bundled infrastructure
  database.** The Grid Builder estimated the rating of every DC line from
  its voltage and circuits. A link whose two ends lie at the converter
  stations of one link of the database now has that link's rated power as a
  whole, whatever its circuits, poles and parts, and so do its converters:
  three links of one network get 600 MW (819 before), 1,400 (819) and 900
  (655). A rating stated in the data wins. The build report names the links
  rated this way.

- **Saving a project no longer takes substations out of the demand split.**
  Each save gave the buses their role by a rule of its own (`load` below 100
  kV or at a transformer's low side) and the split offered only the `load`
  and `mixed` buses, so a network built from 110 kV up and saved gave its
  demand to a few of them. The equal split of a new network, the roles and
  the spatial split now choose the same buses, the delivery bus of each
  substation, and the role follows from the demand a bus takes: a bus
  without demand is saved as `connection`. A role picked in the bus form is
  kept. In the 110 kV network of one country the demand goes to 1,157 buses
  instead of 521, and what its lines and plants cannot serve falls from 47.6
  to 30.7 GW of 90; in that of another, to 2,131 instead of 785, and from
  49.6 to 25.3 GW of 150. Run the demand step again to split a saved
  project's demand anew.

- **The results file holds the AC power flow verification.** The check of a
  DC dispatch (`power_flow_mode: dcopf_ac_verify` or
  `ac_power_flow.enabled`) reached only a debug line of the log. Each year now
  has a group `ac_power_flow/` with, per step, whether the power flow
  converged, the losses, the buses outside the voltage limits and the
  branches above their rating, the voltage magnitude and angle of every bus
  and the MVA of every branch, with the names of both. A step that was not
  checked, or whose window failed, is NaN. `esfex summary` and the MCP server
  give its figures as the section `ac_power_flow`, and the run logs one line
  per year, a warning when a limit is exceeded or a power flow did not
  converge.

- **MGA's Hop-Skip-Jump objective is DeCarolis's: it minimises the builds
  the earlier plans used.** Each alternative maximised Σ (1 − 2f) x / x_max,
  with f the share of earlier plans that built more than
  `investment_threshold` MW of a build: every build never used before was
  pushed toward its limit, and every build used in every plan toward zero.
  That was not HSJ. Each alternative now minimises Σ w x, the builds in MW
  of every investment variable (candidate technology site, battery
  technology site power, corridor, per investment period), each weighted by
  the number of earlier plans, the cost-optimal one first, that built more
  than `investment_threshold` MW of it (DeCarolis 2011, after Brill, Chang
  and Hopkins 1982). `diversity_objective` is Σ w x of the alternative's own
  plan. SPORES's `hsj_diversity` is the same objective, weighted by every
  plan before it of any objective. `apply_spores_objective!`,
  `compute_frequency_scores` and `set_spores_objective!` are removed from
  the Julia API; `hsj_elements` and `hsj_weights` are new.

- **SPORES is the scores' loop of Lombardi et al.; the distance and equity
  objectives are gone, and each alternative reports the Gini of its
  builds.** `evolutionary_dist` maximised the deviations d⁺ + d⁻ from the
  cost-optimal plan with only v − ref = d⁺ − d⁻ to hold them: an unbounded
  LP. `max_tech_equity` and `max_regional_equity` were min-max objectives
  that no MGA or SPORES publication uses, and on a 136-bus master HiGHS
  ended both with OTHER_ERROR after 4.5 min each. The three are removed. The
  new objective `capacity_scores` is SPORES as Lombardi et al. (Joule 2020)
  define it and Lombardi, Pickering and Pfenninger (Applied Energy 2023)
  refine it, computed as Calliope 0.7 does: `num_alternatives`
  alternatives, each minimising every build of every site, battery site and
  corridor weighted by a score computed from the plans before it.
  `master_problem.mga.scoring_algorithm` chooses the scores:
  `evolving_average` (default) or `relative_deployment`. The loop stops at
  its first unsolved alternative and lists the rest in `/mga/@failures`.
  `num_alternatives` now applies to both methods. Every alternative group of
  `/mga/` (and of `/mga/systems/<name>/`) has the attributes `gini_nodes`
  (the Gini of its builds among the nodes, weighted by their demand, as
  Sasse and Trutnevyte 2019 measure regional equity) and
  `gini_technologies` (among the technologies). The Studio's SPORES
  checklist shows "SPORES scores", "Min total build" and "HSJ diversity",
  with a "Scores:" choice. A YAML file that names a removed objective is
  refused by the schema with the list of valid values.

- **The risk coefficient the Risk & Resilience Workbench writes is the
  expected share of a year an element is in service, not its chance of
  surviving the extreme event.** The coefficient of a generator, battery or
  technology was one minus the probability of complete damage at the
  intensity of the highest return period of the hazard data (500 years with
  the Workbench's own data), and the master's capacity adequacy constraint
  counts each unit's capacity times its coefficient in every year: every
  element was counted as if the 500-year event struck it every year. The
  coefficient is now one minus the expected share of a year the element is
  out of service (RISK-17a, RISK-17b), as Hazus computes the loss of
  function (Hazus 6.1 Earthquake Model, Eq. 8-3): each return-period level
  counts with its annual probability, and each damage state the element's
  curves have with its probability and its mean restoration time (Hazus
  Table 8-27: substations 1, 3, 7 and 30 days from slight to complete,
  generation plants 0.5, 3.6, 22 and 65 days; transmission lines the 3 days
  of a tower's repair, Ouyang and Dueñas-Osorio 2014). The days are data the
  user can change (`risk.restoration_days`). It is a rate, like the forced
  outage rate adequacy studies derate capacity by. The expected annual loss
  counts each damage state with the damage ratio of Hazus Table 11-18. In a
  136-bus system assessed with the Workbench's public hazard data, the
  coefficients of its 179 generator locations went from 0.20-0.52 to
  0.9909-0.9967 (median 0.9946). Projects that hold
  coefficients written by an earlier version keep them until the Workbench's
  assessment is applied again.

- **Wildfire in the Risk & Resilience Workbench is the annual burn
  probability of the site, from the satellite record of burned area.** The
  wildfire fetcher asked NASA FIRMS, with a key the Workbench does not have,
  for the active fires of the last days around each location and called
  their count a fire weather index; its fragility curves cited HAZUS, which
  has no wildfire model. The intensity is now the share of the burnable land
  of the site's 0.25° cell that burns per year, cropland burning left out,
  averaged over 2002-2022 (GFED5.1 burned area over the GFED5 burnable area,
  both CC BY 4.0). The first fetch downloads the record from Zenodo (305 MB,
  checked against its published checksums; 233 s in a test) and keeps a
  world grid of 0.7 MB in the cache, so later fetches need no network. When
  its site burns, an element loses 30 % (a transmission line 60 %): the
  loss of value of power plants, substations and high-voltage lines at the
  highest flame-length class in a wildfire risk assessment made with the
  method of the US Forest Service, taken as an upper bound because burned
  area tells no flame length. No measured fragility of power assets to fire
  exists, and no assessment gives a value for solar, wind, storage or hydro
  plants, which take the one of power plants (RISK-12b). Wildfire has no
  return period: it enters the risk coefficient and the expected annual
  loss, makes no hazard scenario, and the screening gives it no level. In a
  136-bus system the 194 locations burn with a probability of 0 to 10.2 %
  per year (median 2.5 %), which is 0.13 % of the year out of service for
  the median plant (30 % of its capacity for the 65 days of a generation
  plant's complete damage). `WildfireFetcher`'s source is `gfed5` (was `firms`),
  its intensities are held without return period in 1/year, and the 21
  built-in wildfire curves are removed; curves loaded by the user for
  wildfire are still used.

- **A hazard scenario of the Risk & Resilience Workbench is one hazard at
  one return period, with the annual probability of that return period.**
  The scenarios were one per location and hazard, and each took as its
  probability the chance of complete damage once the most extreme event of
  the data has struck (capped at 0.5); their sum went past one, the year
  without a disaster disappeared, and the probabilities were scaled down to
  add up to one. There is now one scenario per hazard and return period
  (RISK-17c): it strikes every location with the intensity that location has
  for that return period, and its probability is the one of that return
  period in a year, `1/T_k - 1/T_{k+1}`. Each element is out of service with
  its probability of any damage, and the scenario lasts the expected
  restoration time of the capacity it takes out (RISK-17a). The hazards are
  independent, as in the risk coefficient, so the year without any disaster
  has the probability `Π_h (1 - Σ_k π_h,k)`; reducing the scenarios no
  longer scales their probabilities. Wildfire, without return periods,
  makes no scenario. The scenario panel no longer offers the importance and
  Latin hypercube samplings, which drew locations by the same conditional
  probability; `ScenarioGenerator.generate_hazard_scenarios` takes no
  `method` or `n_scenarios`, and `ScenarioGenerator` no `seed`. Its text no
  longer says that the scenarios feed the stochastic optimization: they feed
  the resilience metrics and the exports, and the optimization reads risk
  only through the risk coefficients.

- **The Risk & Resilience Workbench takes its hazards from published hazard
  maps.** Its own estimates were wrong: the cyclone record counted the
  basin's 2,295 storms as 2,295 years, took each storm's central wind at a
  site within 200 km and gave a 10-year wind above the 100-year one; the
  earthquake query read the last 30 days of the USGS catalogue or the 50
  oldest events of ISC and turned the largest into a ground acceleration
  with a formula of its own; river flooding was a fixed function of the
  discharge ratio (about 0.2 m wherever a river runs); sea level rise gave
  the same depth on the shore and inland, as damage that lasts the whole
  year; the tsunami read fields the NOAA service does not have, so it was 0
  everywhere; and the volcanic layer has no explosivity index, so the ash
  rule gave at most 0.1 mm, also at Etna. Now: cyclone = STORM wind per
  return period (Bloemendaal et al. 2020, CC0), turned into a 3-second gust
  with the factor 1.38 of WMO/TD-No. 1555; earthquake = the GEM 2023 global
  map of peak ground acceleration on rock for 475 years, other return
  periods by the EN 1998-1 law with k = 3, downloaded only after the user
  accepts its licence (CC BY-NC-SA 4.0, non-commercial), or the user's own
  rasters; river and coastal flooding = WRI Aqueduct Floods depth maps (CC
  BY 4.0), read pixel by pixel from the remote files; sea level rise is now
  coastal flooding with return periods (2030, 2050 or 2080, RCP4.5 or 8.5,
  median sea level, no subsidence by default); tsunami = the run-up of the
  Global Tsunami Model at the nearest coastal point (CC BY 4.0), within 10
  km of the coast (ThinkHazard); volcanic ash only from the user's rasters.
  Each download is checked against its published checksum and only small
  results stay in the cache. In a 136-bus system the six hazards were read
  for its 195 locations in 33 minutes, most of it the first downloads.

- **The Risk & Resilience Workbench asks for return periods of 10, 25, 50,
  100, 250, 500 and 1,000 years by default.** It asked for 100 and 500, and
  offered none below 50, so every event more frequent than once in 100
  years counted as none.

- **The resilience metrics of the Risk & Resilience Workbench are the loss
  of load expectation and the expected energy not supplied of a year.**
  They took the whole multi-year demand file as one year's demand (707 TWh
  for 26 years), applied the damage of the worst element to the whole
  capacity, and added the hazards as if they excluded each other: a 136-bus
  system had a loss-of-load probability of 0.995 and 686 TWh of energy not
  supplied a year. Each scenario now leaves the capacity of every element
  times one minus its damage, and its LOLE and EENS are counted against the
  hourly demand of the first year of the demand files, over the scenario's
  duration (Billinton and Allan); the year adds them with the scenarios'
  probabilities (RISK-22, RISK-23). For each scenario the Workbench shows
  the capacity lost and how long it lasts (Λ and E of Panteli et al. 2017).
  The resilience index, the four ISO capacities, the redundancy index, the
  recovery time objective and the average recovery time, which had no
  established formula, are gone. The same system now has a LOLE of 28.0
  hours a year (LOLP 0.0032) and 53,313 MWh not supplied a year, against a
  demand of 22.9 TWh and a peak of 3,394 MW. Variable renewables count at
  their rated power.

### Fixed

- **The model clock keeps its standard offset in a year that is all
  daylight saving time.** The offset of a zone was the smaller one of
  1 January and 1 July of the current year. Cuba keeps its daylight saving
  time from March 2026 to November 2027, so with the 2026f time zone
  database the clock `America/Havana` went from UTC-5 to UTC-4 on 1 January
  2027, and the series written from that day were one hour away from those
  of the same case written before. The daylight saving time in force is now
  taken out of both offsets.

- **Energy and income count the hours of each step.** With steps longer than
  one hour, `total_generation` and `total_revenue` in
  `technology_selling_prices/` were sums over the steps: with 2-hour steps,
  half of the MWh and of the dollars. So were, in the Studio, the charts of
  income and cash flow, the energy of the generation mix and of the
  batteries, the generation of the dashboard, the CO₂ of one system in its
  trajectory, the total of load shedding and curtailment of a unit commitment
  run, and the yearly totals of the map. The charts by hour also numbered the
  steps instead of the hours, and counted them as hours. Results with 1-hour
  steps do not change. The groups of sales now state their `units`, and the
  Studio converts the files that do not have it.

- **The net load duration chart gives the right share of hours with a
  surplus.** It divided the hours by the 101 points of the curve.

- **The Studio shows each system of a joint run with its own figures.** The
  chart of system metrics gave every system the renewable share and the
  income of the whole run, and divided the cost of the whole run by the
  generation of the system. It now takes them from the system's own units;
  the cost is the operating cost of those units, without the penalties,
  which the results only have for the whole run. The same held for the
  charts of income, for the renewable target in the chart of generation and
  for the cost line of the dashboard, which now agrees with its Total Cost
  card.

- **The results window of a run of one system shows its generation.** The
  window opens with the system selected, and its view picked the units by
  the system's prefix, which their names only have in a run of several: the
  charts of generation and investment were empty until "Global" was chosen.

- **The Studio shows a system of a joint run with its development zones.**
  The results of one system (charts, tables, map and dashboard) left out the
  nodes of its zones: in a test file, 40 of the 140 MWh its units generated
  showed. They now include what is generated, built and paid there. The
  results file says whose each zone is in the new attribute
  `zone_node_subsystem`; the results of earlier runs do not say it, and show
  as before until the case is run again.

- **A development zone counts for its own system in the plan.** In a run of
  several systems, the nodes of the development zones come after those of
  every system, and the plan took all of them as the last system's: what was
  built in the zone of another system counted for the last one's renewable
  target, growth cap and curtailment limit. The dispatch already gave each
  zone to its system. In a case of two systems, with a target of 60 % for the
  first and new solar possible only in its zone, the plan left it at 40 %,
  paid the shortfall and gave the second one the solar; with the same
  capacity built, the first now reaches its 60 %. The results of each system
  in the alternative plans, and the flows between systems of the results
  file, follow the same rule. Runs of one system, or without development
  zones, do not change.

- **Storage and reservoir rows without a family in the report of binding
  constraints.** The rows of the minimum state of charge of a battery
  technology and of the daily balance of a reservoir
  showed under their raw name, without a description and in "$/unit". They
  now have their family, their code and their unit. See
  [Families in the binding report](constraint-catalog.md#families-in-the-binding-report).

- **The initial renewable share counts what a node sends to the others, and
  a reservoir's water.** The share the run starts from took each node's
  renewables only up to that node's own demand, so the surplus the network
  takes elsewhere was lost. A unit with a reservoir counted at full power
  all year, whatever its inflow. The growth cap of the first year
  (`max_annual_increment`) and the highest target a year may be asked for
  are measured from this share: with a small increment, the first year
  curtailed renewables the system already had. The share now takes, each
  hour, the renewables of the whole system up to its demand, and a
  reservoir has the energy of its water. In a 136-node case it goes from
  4.2 % to 4.7 %, and the solved plan has 5.0 % in its first year. The cap
  on the target of each dispatched year counts the same way.

- **Reservoirs in cascade work in runs of more than one node.** Such a run
  puts the name of the system before the name of each unit, and
  `cascade_downstream` kept the name as written, so no unit matched it and
  the lower reservoir got no water from the upper one, without a warning.

- **A candidate technology declares its reserve by its class.** A technology
  whose file did not say `reservable`, and every one the PyPSA and OSeMOSYS
  importers created, was saved as `reservable: true`, solar and wind
  included. It is now `false` for a variable renewable (sun, wind, ocean,
  water) and `true` for the others. No result changes: the model gives a
  variable renewable no reserve whatever its file says. A value written in
  the file is kept.

- **`ESFEX.version()` gives the version of the package.** The Julia module
  answered 0.1.0 in every release. It now reads the `version` of its
  `Project.toml`, which a test keeps equal to the Python package's and to
  the one of the citation data.

- **Benders models the critical days of the monolithic master.** With
  critical days (`critical_days`, 3 by default) a run with
  `solver_method: benders` modelled the representative days only, each for an
  equal share of the year, and said so in the log: it planned another system
  than the monolithic master. Its subproblems now hold the same days with
  the same weights. A three-year case with five representative and two
  critical days gives the monolithic master's cost to 1e-6.

- **Benders pays each year's fuel prices.** With `fuel_price_growth`, the
  Benders subproblems charged every year the price of the first: with gas
  growing 150 % a year, a two-year test case cost
  0.234 under Benders against 0.349 in the monolithic master. They take the
  year's prices, as the monolithic master, also in a myopic year's master.

- **A myopic run with Benders measures the growth cap from the year
  before.** A Benders master reported a renewable share of demand of 0 for
  its last year, which is the only year of a myopic master, so each year's
  cap (`max_annual_increment`) started from nothing: with a cap of 10 points
  a year and a 60 MW load it built 6 MW of solar the first year and 0.03 MW
  in each of the next two, where the monolithic master builds 6 MW a year.
  It reports what its subproblems reached.

- **A Benders run stopped at its iteration limit says so.** It ended as
  `OPTIMAL` with a gap above the tolerance (0.71 % after 8 iterations of a
  three-year master) and the run went on as if solved. The result now says
  whether it converged (`converged`, with the status `ITERATION_LIMIT` when
  it did not), and the run takes the plan with a warning that gives its
  cost, the bound and the gap, as a monolithic master stopped at a limit.

- **A Benders run that solves the monolithic master says so, and solves it
  as one.** With alternative plans (`mga.enabled`) the run solved the
  monolithic master without a line in the log; it now warns, as with TSAM
  periods, user investment constraints and `budget_scope: total`. In all
  four cases the monolithic master kept the options of a Benders run, so a
  HiGHS master was not solved by the interior point ESFEX chooses for it.

- **The solver options reach Benders.** `solver.options` and
  `master_problem.solver_options` did not reach the Benders master, nor its
  subproblems under HiGHS. Both take them; HiGHS still solves the
  subproblems on one thread and with its presolve unless the options set
  `threads` or `presolve`.

- **The result of a Benders run keeps the money spent against the budget.**
  `budget_spent` and the investment made before the horizon were empty in a
  Benders result; they are the Benders master's, as in a monolithic one.

- **Every row of a Benders model has a name.** The rows of the copies of
  the master's capacities had none, and the rows of the different days of a
  year shared their names; each day's rows end in `_y{y}_d{d}`, as in the
  monolithic master.

- **The capacity factor of what the master built is that of its node.** On a
  network with more buses than nodes, `capacity_factor/` and the fixed O&M
  in the operating cost divided the output of a node by the MW of the bus
  with the same number: in 2040 the solar PV built in one case had a mean
  capacity factor of 18.2 at one node. They take the MW of all the buses of
  the node.

- **The financial analysis counts the MW of every node.** The installed
  capacity and the capacity factor of a technology took its largest node,
  and batteries had 0 MW: 17,937 MW of solar PV in 136 nodes appeared as
  265 MW with a capacity factor of 5.9 instead of 0.18.

- **The Technology Performance chart weighs by energy.** It averaged the
  hours with output only, so a solar plant showed its capacity factor by
  day. The capacity factor is now energy over MW and hours, and the LCOE
  of a technology that of its units weighed by their energy, as in the
  Revenue & Profitability chart. The LCOE of the results of older versions,
  an hourly operating cost, is not drawn.

- **A reduced node with two frequencies keeps one set of voltage levels for
  each.** Simplification level 2 made one set of buses for every piece of
  network inside such a node, so buses of one voltage and one network were
  left apart when their lines met in another node, and the node's
  transformers reached one piece only. In a network of 150 nodes one node
  had eleven buses, six of them at 154 kV and 60 Hz; the network goes from
  451 reduced buses to 425. In 18 days of dispatch of one case the unserved
  energy falls from 483 to 406 GWh.

- **Two voltage levels of a reduced node are always joined inside it.**
  Where the data has no transformer in the node and its levels meet only
  through other nodes, the demand of the lower level depended on the lines
  of those nodes. The level now takes a transformer from the next one above,
  rated as PyPSA-Eur rates those of a station (the larger sum of line
  capacity of its two buses), and the build report names it with the
  distance between the two levels. Levels of two AC networks (two
  frequencies, the sides of a converter) take none. One network gets 36 and
  another 12; in the same 18 days the unserved energy goes from 406 to 376
  GWh in the first, with no gain in February, and from 45 to 23 GWh in the
  second. A network reduced earlier keeps its buses until it is built again.

- **Benders solves a network without losses with HiGHS 1.16.** The solve of
  a day could end "Dual simplex ratio test failed due to excessive dual
  values" in every iteration, and the run found no plan. The second attempt
  now scales the objective down, as HiGHS asks.

- **ERA5 from Copernicus (`era5_atlite`) works at every place.** The solar
  profile and the wind one asked for a box around each place that is
  smaller than a cell of ERA5's 0.25° grid: 164 of 200 random places had no
  cell in it, and the profile failed. The nearest cells are now asked for,
  in one request a year for all the places of the profile, and the file is
  kept. The Copernicus route was checked with atlite 0.4.1 and 0.8.0 on
  ERA5 values taken from Open-Meteo, not with a download from Copernicus.

- **The Wind and Solar PV wizards end their regional analysis.** The wind
  one stopped with an error (`'WindAnalysisSummary' object has no attribute
  'total_cells'`) and the solar one ended without the table of its cells,
  so there was no map, no development zones and no way on to the next step.
  A test now runs both wizards from the domain to the profiles.

- **The capacity of a wind or solar development zone comes from its suitable
  land.** The wind wizard counted one turbine per grid cell, some 3 MW in
  700 km², and the solar one 30 MW/km² over the whole zone, towns and sea
  included; that is the most the master can build in the zone. Both now
  multiply the area with a suitable land cover, read over the whole of each
  cell and not only at its centre, by a density: 3 MW/km² for onshore wind,
  2 for offshore wind and 5.1 for ground-mounted PV, the values of
  PyPSA-Eur, and 30 for floating PV as before. It can be changed in the
  wizard's zone criteria (**Capacity Density**), and each zone shows its
  suitable area. With the land cover of an island, a wind zone of 13 cells
  with 5,502 km² of suitable land goes from 39 MW to 16,507 MW. Offshore and
  floating plants count water only: grassland and other land used to be
  suitable for them. A zone in the open sea no longer comes out for an
  onshore plant.

- **Minimum up and down times last across dispatch windows.** With unit
  commitment, a window knew which units were on in the step before it, but
  not for how long, so what was left of `min_up` or `min_down` was forgotten
  at every window's start. In a test with windows that keep 24 h, a unit with
  72 h of minimum down time was off for 6 h and one with 60 h of minimum up
  time ran for 3 h. Each window now gets the status of the steps before it,
  as many as the longest minimum time, and applies what is left, as PyPSA
  does; a scheduled outage that takes the unit off ends its minimum up time.
  In the Julia API, `generator_status_before` replaces
  `generator_initial_status`.

- **A custom constraint can name a battery technology.** The technology of
  `bat_tech_power_investment` was looked up among the generation
  `technologies`: the key of a battery technology was an error, and the key
  of a generation technology selected the battery technology at the same
  position. It is now the key, or the position, in `battery_technologies`; a
  constraint that used a generation technology's key is an error that names
  it. `bat_tech_capacity_investment` (MWh) takes names too, and the Studio
  offers it. A position in place of a key, for any unit or technology, was
  an error in a run (`unknown technology '<system>__1'`).

- **Each system of a joint run pays its own prices.** A run of several
  systems took the highest of each penalty for all of them, and for a fuel
  that two systems name alike the price, energy content and emission factor
  of the last one. With one system at 20 and the other at 7 $/t of CO2 both
  paid 20. The price and the energy content count where the fuel is bought
  (`enable_primary_energy`); without it each unit was already charged its
  own `fuel_cost`. Each system now keeps its `penalties` and `fuels` over
  its nodes, in the master and in the dispatch; `loss_of_inertia` and the
  price of a line's overload, which several systems share, stay at the
  highest. Two systems without a link between them now cost what they cost
  in separate runs, in the master's objective and in each cost of the
  dispatch. A system with `max_curtailment_ratio: 1` no longer removes the
  limit of the others. The settings a joint run has once (`discount_rate`,
  `stochastic_scenarios`, reserve margins...) are still the first system's,
  and a warning now names those another system sets differently. A
  `fuel_route` link between systems that measure the fuel in different units
  is an error. The Benders master refuses a run whose systems have different
  penalties. Results change for runs of several systems with different
  penalties or fuel data; the others build the same models.

- **Ramps limit the units that stay on.** With unit commitment, a unit whose
  `min_power` was above its ramp in one step could not start, or stop: a
  unit with a minimum of 80 % and a ramp of 5 % per hour never started in
  3-hour steps, and the demand was shed. A unit now starts at up to its
  minimum output, or its ramp when that is more, and stops from up to that
  level, as in GenX. In all modes, the power lost with the availability is no
  longer held by the ramp-down: an outage of a unit, battery or electrolyzer
  that was running left the window without a solution when the unit could
  not ramp down in one step.

- **Each fuel tank and each route has its own investment cost, limit,
  lifetime and construction time.** The master took one set per fuel, that of
  the first storage facility and the first pipeline that name the fuel, for
  every node and route. The cost and the limit that the Studio's Investment
  Portfolio has for a storage facility were not read either.

- **Solar profiles from Open-Meteo no longer come one hour late.** It gives
  a radiation mean at the end of its hour (13:00 to 14:00 is labelled
  14:00), and the profile took the label as the start. At one site the
  centre of the day's production was at 12.8 h with solar noon at 11.8 h.
  NASA POWER labels the start of the hour and was right.

- **The network reduction keeps apart two AC networks that a DC link joins.**
  Where both ends of a DC link fall in the same node, as on the two shores of
  a strait, the reduction to one bus per node and voltage level merged the
  buses of the two networks, which then were one synchronous network.

- **A scheduled outage of a line or transformer affects the line of its own
  system only.** In a project with several systems, a line of another system
  with the same id was put out of service too.

- **Deleting the last custom constraint or the last scheduled interruption in
  the Studio is saved.** The project kept the old ones, which came back when
  it was opened again.

- **The Studio's Solar PV and wind resource analyses start again.** Both
  stopped with an error (`unexpected keyword argument 'polygon'`) when the
  analysis was run. They now score the points inside the drawn domain.

- **The Studio keeps the investment parameters of the fuel infrastructure.**
  Saving a project wrote each fuel storage facility and route with the
  fields of its form only: `investment_cost`, `expansion_limit`, `lifetime`,
  `efficiency` and `max_hourly_dispatch_rate_fraction_of_capacity` of a
  loaded file were lost, and the next run took their defaults.

- **The PyPSA and OSeMOSYS importers bring units built later in with their
  year.** A PyPSA generator or storage unit whose `build_year` is after the
  first year was imported as new and in service from the start; an OSeMOSYS
  step of `ResidualCapacity` that starts later was kept out by an outage
  window, paying its fixed O&M meanwhile and with its age counted from the
  first year. Both now set `in_service_year`.

- **The yearly investment cost of the result charts is the plan's.** The
  generation mix, the cash flow and the system metrics priced each
  technology at the mean of its `invest_cost` over all the nodes, whatever
  the node of the build, and a battery technology at its power cost alone,
  without the energy cost. In a run of several systems, the metrics of one
  system counted the builds of all of them. They now use each build's cost
  at its node, power and energy, as the dashboard and the financial analysis
  did.

- **The demand of a reduced node goes to every voltage level that delivered
  it.** Simplification level 2 leaves one bus per node and voltage level,
  all at one position, and the demand step read them as one substation: the
  whole demand of the node went to its lowest level, however small the
  transformers behind it. In a network of 137 nodes and 443 buses a 22 kV
  bus behind 500 MVA took 2,124 MW, and 15 buses had a peak above the
  capacity of their branches, by 9.0 GW in all. Each delivery point a
  reduced node keeps now names the reduced bus that absorbed it
  (`_gui_layout.delivery_points`, `[lat, lng, bus_id]`), and that bus takes
  its demand, as PyPSA adds up the loads of the buses of a cluster. The
  shares by voltage are those of the network before the reduction. In that
  network one bus stays above its capacity, by 0.3 GW. In an island network
  the peak that lines and transformers cannot carry falls from 5.1 % to
  zero. The split by building footprints follows the same points, and before
  a forecast the demand of a node is shared in equal parts per substation. A
  project reduced earlier keeps its split until its network is built and its
  demand forecast again.

- **A substation tagged only with its highest voltage gets its
  transformer.** The Grid Builder joined two voltage levels when their buses
  lay within 300 m, but in a large yard the lower-voltage lines end up to 1
  km from the centre OpenStreetMap gives for it. The buses whose nearest
  substation is the same one, within the station merge radius and up to the
  voltage of its tag, are now one station and get the transformer.
  Converter, switching and traction stations do not count, and two
  substations of their own still get none between them. One country goes
  from 73 to 89 transformers (12 of them 345/154 kV and 4 of 765/345 kV) and
  another from 735 to 777; those of five island systems do not change.

- **The master is solved by HiGHS when the configured solver is one of the
  AC formulations.** With `ipopt`, `clarabel` or `scs`, which the exact
  formulations and the relaxations need for the dispatch, the master, a
  linear program, went to that solver too, with its options. HiGHS now
  solves it with its default method for the master, the same threads, time
  limit and log, and the options of `master_problem.solver_options`. The
  mid-term schedule already did this.

- **The SCOPF sees transformers and scheduled outages.** The factors that
  say where the flow of a tripped line goes (LODF) were computed on the
  lines alone and on the whole network at every step. A line that closes a
  loop through a transformer looked radial and its outage was not checked,
  and the flows after other outages were wrong: by more than 5 % of the
  tripped line's flow for 162 of the 190 lines of one network and 78 of the
  187 of another. The factors now come from the branches of the DC flow
  itself, those in service at each step. Transformers have post-outage
  limits and outages of their own, as in PyPSA's
  `optimize_security_constrained`, and a derated branch keeps its derated
  limit. In the results, `trans_reserve_duals` and `binding_contingencies`
  number the branches as their flows: lines, without those with both ends on
  one bus, then transformers; the direction is from the lower-numbered bus
  to the higher. Without transformers or scheduled outages the factors are
  the same as before.

- **Downloads no longer carry a personal email address.** The Grid Builder's
  requests to Overpass and to the servers of the WRI and GEM plant databases
  gave the author's address in their `User-Agent`, from every installation.
  They now name the program and its public page.

- **A transformer between two voltage levels has no tap in the AC modes.**
  The ratio of its two voltages was taken as an off-nominal tap ratio when it
  lay between 0.5 and 2, so a 230/138 kV transformer had a tap of 1.67. In a
  two-bus system with one, the AC verification put the low side at 0.57 p.u.,
  and the SOC and polar AC-OPF were infeasible. The tap ratio is now the ratio
  of the transformer's voltages over that of its buses, as in pandapower: 1
  where they agree. `tap_ratio_min` and `tap_ratio_max` now hold in the AC
  verification and in the admittance matrix of the AC-OPF too, which used
  0.5 and 2. The PyPSA importer names the transformers whose tap ratio it
  takes as 1.

- **`acopf_sdp` solves with Clarabel on Julia 1.13.** Clarabel 0.7.1 ended
  every semidefinite problem tried there without an optimum, down to three
  buses (it solves them with Julia 1.11 and 1.12). ESFEX now takes Clarabel
  0.11.1 too, which solves them there. That version needs Julia 1.10; with
  Julia 1.9, Clarabel 0.7.1 stays.

- **A fetch keeps the plants of a dense country.** The OSM fetch kept 25,000
  features, the network first. One country at 60 kV has 39,638 network
  elements, so all its OSM plants were left out, 1,209 of them with a stated
  capacity (261 GW), and only the log said so. The limit is gone from the
  Studio, `esfex grid fetch` and the MCP server.

- **`esfex grid fetch --country` takes in the coast and the sea of the
  country.** Plants and substations were clipped to the 1:10m outline of
  Natural Earth, which leaves out harbours and reclaimed land. A point is
  now the country's when it lies in the outline or, at sea, when the nearest
  land is the country's and within 200 nautical miles. The land of a
  neighbour never counts. At 60 kV and 1 MW, one country goes from 118.7 to
  180.5 GW and another from 306.9 to 363.9 GW. A region given as a polygon
  or a file stays exact.

- **`esfex grid build` reports the capacity it builds.** `generation_mw`
  multiplied each plant's capacity, already the plant's total, by its
  number of units. Only the report was wrong.

- **Nodes can be placed by hand in a study area with islands.** Adding a
  node by row and drawing the node territories took the area as one ring
  and failed on an archipelago.

- **The AC verification checks the steps the dispatch keeps.** With a
  rolling horizon it chose its steps over the whole window, so with
  `check_hours: peak` the one step it checked could lie in the look-ahead,
  which the next window dispatches again.

- **The AC power flow compares apparent power with the ratings.** The
  overload check of the verification and of the Studio's AC power flow, and
  the Studio's loading percentages, used the active power alone: a line of
  32 MW feeding 30 MW at a power factor of 0.9 (33.3 MVA) was not an
  overload. They now use √(P² + Q²) at the more loaded end, in MVA; the MW of
  a line's `capacity_mw` count as MVA, as in the AC-OPF.

- **The AC power flow gives the flow of a transformer between distant voltage
  levels.** The solution treats a voltage ratio outside 0.5-2 as nominal, but
  the flows were computed with the ratio itself: a 220/66 kV transformer
  feeding 30 MW was given 164 MW and 3,464 MVAr, and an overload.

- **A DC line at its rating is not an overload of the AC verification.** Half
  of its losses were added to the flow the dispatch limits.

- **A line without capacity carries nothing in the AC-OPF modes.** A
  `capacity_mw` of 0 or missing meant no limit there, while the DC flow
  carries nothing over it, so an AC-OPF dispatch served load over a
  development zone's interconnection that the master had not built. Lines and
  transformers below 0.1 MW, the threshold of the DC flow, are now out of the
  AC network: they carry nothing and tie no voltages.

- **Each dispatch window brings the fuel tanks back to their initial
  level.** What a tank held at a window's end was worth its price, so where
  the fuel has no import cost, buying it to store it cost nothing and the
  solver chose what was bought: on the same 320 h unit commitment of one
  system, Gurobi bought 65,589 t of a biomass no unit burnt and HiGHS none,
  and gross purchases were 91.7 and 20.6 M$ at the same cost. A tank now
  goes back to `initial_storage_level` by the last step a window commits and
  by its last step (PE-5f). Fuel it is short of costs its price once more,
  stock above the level is worth nothing, and when supply does not reach the
  tank still serves what would cost more than about twice the fuel. No fuel
  without a use is bought, and on that case both solvers now buy the same
  within 4 t per fuel. These end-level prices are not in the reported costs.
  Stocks that used to run down are now shipped back in, which on that case
  adds 1.3 M$ of transport (0.18 % of the total). The `Hydrogen` tank and
  the master's representative days do not change.

- **With TSAM, a battery the master builds shifts energy between days, as
  an existing one.** With `tsam_inter_period_linking` (the default), the
  master carried the level of the existing batteries and of the
  reservoirs through every day of the year (Kotzur et al. 2018), but
  closed each period of the battery technologies it may build on itself,
  so what it built could not carry energy from one day to another. The
  battery technologies now have the same inter-day state, one per site
  and year, within `soc_min` and `soc_max` × the energy built and in
  service that year. A candidate and an identical existing battery give
  the same cost, and the weighted net charge over the year is zero. New
  rows and variables `bt_soc_link_*`, `bt_soc_delta_*`, `bt_soc_intra_*`
  and `bt_soc_inter_*`, in the master diagnostics with those of the
  existing batteries. The masters with representative days, and Benders,
  which has no TSAM periods, do not change.

- **The AC verification leaves open the lines the dispatch does.** A line
  without a capacity, or on a scheduled outage, was still in the network of
  the verification: in a triangle whose direct line is out, the dispatch
  sends its 60 MW the other way and the power flow sent 40 of them over the
  open line.

- **The study region shows its own area.** The status line of the region
  step gave the area of the box around the region: 394,800 km² for a country
  of about 100,000.

- **The demand forecast leaves out the parts of the network without a
  plant.** OpenStreetMap leaves many of them joined to nothing, and the
  demand of the places near them went there, where nothing could serve it.
  Those places now go to the nearest substation of a grid with a generator
  or a battery. A separate grid with plants of its own, such as an island,
  keeps its demand, and the role `load` picked in the bus form gives a bus
  demand all the same. In the same 110 kV networks, what cannot be served
  falls to 23.3 GW of 90 in one and 11.9 GW of 150 in the other.

- **The master chooses the level at which a reservoir starts and ends each
  representative day.** Every day of every year started and ended at
  `reservoir_initial_level` × the capacity in service, as the batteries
  did at `soc_initial`. A small reservoir could not use its whole
  capacity at the hours that need it: in a test with 300 MWh to move from
  the first half of the day to the second, the master built a 600 MWh
  reservoir so that the day could start half full; it now builds 300 MWh.
  An initial level below the minimum level also made the master
  infeasible. Each day still ends at the level it starts with, so
  no day creates water. `reservoir_initial_level` is now only the level at
  the start of a dispatched year; periods linked by TSAM do not change.

- **A direct-current link reaches the right frequency at a station that has
  both.** The Grid Builder joined each end of a DC link to the AC bus of the
  closest voltage in its station, whatever its frequency. At one such
  station, the link that comes from the 60 Hz side ended on a loose 60 Hz
  stub, three buses in all. Where the station's AC buses state two
  frequencies, the end now takes the one the other end of the link does not
  run at, and the build report gives it.

- **SOC and QC windows no longer end in `NUMERICAL_ERROR` over idle line
  limits.** The relaxations carried two second-order cones per branch and
  hour, and Gurobi's barrier stopped after a few iterations in some windows.
  The model is now solved without the cones, those of the branches and hours
  that pass their MVA limit are added, and it is solved again until none
  does, as PowerModels does; the result is the optimum with every limit. In
  a year of one case in 48 h windows (209), 81 windows failed with SOC; now
  all of them solve, with SOC and with QC.

- **The AC-OPF modes write their line flows and losses, and no invented
  angles.** Flows were missing from the results and losses were 0 in the
  five AC modes, and the SOC, QC and SDP relaxations wrote every voltage
  angle as 0. Flows and losses are now computed from the solved voltages,
  with the DC results' layout and direction. The relaxations do not
  determine the angles, so their results have none, and the Studio shows
  none.

- **The master chooses the level at which a battery starts and ends each
  day.** Every representative day of every year started and ended at
  `soc_initial` × the energy, for the existing batteries and for those it
  builds, a limit the dispatch does not have. Each day still ends at the
  level it starts with. `soc_initial` is now only the level at the start of
  a dispatched year. On a 26-year master (4 representative days and 1
  critical day), with the level fixed at 20, 50 and 80 % the plan had 17.5,
  27.9 and 27.3 GWh of new batteries; with it free, 30.7 GWh, at a total
  cost 0.06 to 0.12 % lower.

- **An inter-system link has its own investment cost and limit.** They were
  written into its two end nodes, so the nodes' own lines cost what the
  link did, and the link could grow up to what its nodes allowed their
  lines. In a test with domestic lines at 0.1 M$/MW and a link at
  1.5 M$/MW limited to 2,000 MW, the domestic lines of the end nodes cost
  1.5 M$/MW and the link could gain 5,000 MW.

- **The master can build an inter-system link of 0 MW.** Such a link, the
  way the guide proposes a new interconnection, had no line in the master's
  network. The same holds for a domestic line of 0 MW between two nodes
  that allow transmission investment.

- **Links between the same two nodes add up in the master**, which counted
  only the largest while the dispatch had them all.

- **The flow of a DC line is controlled.** The models did not read
  `current_type`: a DC line beside AC ones took the share of the flow its
  reactance gave it. DC lines, domestic or between systems, are now outside
  Kirchhoff's voltage law in the master and the dispatch, out of the PTDF of
  SCOPF, and a controlled transfer in the AC formulations and the AC
  verification. The network reduction leaves them as they are.

- **An inter-system link keeps its current type, voltage, frequency,
  circuits, susceptance and bus.** A DC link of 60 Hz ran as an AC one of
  50 Hz between the first buses of its nodes. In the Studio, the current
  type of a link between AC buses can now be chosen.

- **The AC modes use a network given only by `nodes_connections`.** The DC
  formulation turns each connection of the matrix into a line; the five AC
  modes read only `transmission_lines_geo`, so without it the nodes were
  islands, and their load went unserved without a warning. All of them, and
  the AC verification of a unit-commitment dispatch, which skipped such a
  system, now run on the lines of the DC formulation, with its reactance and
  `default_r_to_x_ratio`.

- **SOC and QC have prices with Gurobi.** Gurobi returns no duals for a
  conic problem, and ESFEX wrote the prices as 0. When the solver returns
  none, ESFEX now solves one more LP, with each cone replaced by its tangent
  plane at the solution, and takes the prices from it. In the windows tried
  they match Clarabel's, and the LP adds 10 to 20 s per window. A step
  without a price is NaN in the results file, no longer 0, and the selling
  prices average the steps that have one.

- **Clarabel solves a dispatch with fuel tanks.** On one case it ended
  `DUAL_INFEASIBLE` in the first iteration: it has no presolve, and fuel
  stocks of up to 60,000 units beside costs in dollars were out of its
  range. ESFEX now gives it the fuel in thousands, the objective over its
  largest coefficient, bounds in place of rows with one variable, and no
  variable whose value is fixed, and returns values and duals in the model's
  units. The 48 h windows tried solve in 60 to 105 s, to Gurobi's optimum.

- **The window after a failed one starts from what is still known.** It
  received the state of the last solved window as if no time had passed: its
  ramps were measured against an output of a window before, and fuel in
  transit arrived a window late. The stocks (batteries, reservoirs, tanks)
  stay at their last known level; the last step's outputs and commitment and
  the quota of a supply period that is over are dropped, and fuel in transit
  keeps its arrival date.

- **HiGHS's option table matches the HiGHS that ships.** `pdlp_scaling` no
  longer exists in HiGHS and is replaced by `pdlp_scaling_mode` (a
  configuration that has it gets a warning and runs without it); the labels
  of `simplex_strategy` and `simplex_scale_strategy` were those of other
  values; and with `solver_method: choose`, the default, the simplex, IPM
  and PDLP options were dropped. They are now passed, as with the other
  solvers.

- **A branch on a scheduled outage is open in the AC-OPF.** Its limit went
  to 0 MVA but it stayed in the network: a line with charging had no
  feasible flow, so the window had no solution, and one without it tied the
  voltages of its ends. It now carries nothing and ties nothing, as in the
  DC flow.

- **HiGHS's feasibility tolerances reach every LP method.**
  `primal_feasibility_tolerance` and `dual_feasibility_tolerance` were
  listed as simplex options, so ESFEX dropped them, with a warning, unless
  `solver_method: simplex` was set: with `choose`, the default, and with
  `ipm`, `ipx`, `hipo` or `pdlp` a run kept HiGHS's 1e-7 whatever the
  configuration said, and the Studio greyed both fields out under the last
  four. HiGHS uses them in every method. They are now always passed and
  always editable. A configuration without them, or with 1e-7, solves as
  before; one that sets another value now runs with it.

- **The Studio keeps a small solver tolerance.** The tolerance fields held
  fewer decimals than their own minimum, so a value such as 1e-9 in a HiGHS
  feasibility tolerance was shown, and saved, as 0, which the solver
  rejects.

- **A dispatch window that fails to solve keeps its hours in the year.** Its
  hours were left out of the year's time series, so every later hour sat at
  an earlier time: a year of one case with the SOC relaxation, where some
  windows failed, had 5,358 steps of generation against 8,760 of demand. The
  failed window's steps are now NaN in every hourly result of the year
  (derived metrics, flows, prices and fuel series included), the year's
  totals add up the windows that solved, and the year records the windows
  that failed and the steps its totals cover (`failed_windows`,
  `dispatched_steps`, `year_steps` on the year's group of the results file
  and on `YearResults`; `dispatch` in `esfex summary`). The readers of the
  results file (Studio, financial analysis, export) skip the NaN steps.

- **A dispatch window that is not optimal is written to a file with any
  AC formulation.** The runner wrote it as `.lp`, which cannot hold the
  cones of the SOC and QC relaxations, the PSD matrix of SDP or the
  nonlinear constraints of polar AC: those windows left only a "Could not
  export LP" warning. They are now written as
  `window_infeasible_y<year>_w<window>.mof.json` (MathOptFormat, read back
  by JuMP's `read_from_file`); linear and quadratic windows keep `.lp`.

- **The objective of an MGA or SPORES alternative reaches the solver in
  the dollars of the cost slack.** It is multiplied by the slack over the
  largest value the objective can reach (`set_alternative_objective!`), so
  its coefficients are not orders of magnitude below the costs and the
  near-optimal bound, which are in $. The factor changes neither the
  feasible plans nor which of them is optimal, and the values written to
  the results are in the objective's own units.

- **A run that asks for MGA or SPORES alternatives and gets none ends with
  an error.** When the solver did not solve the first alternative, the run
  warned, kept the cost-optimal plan and ended as a success. It is now
  aborted after writing the cost-optimal plan to the results: `esfex run`
  says which alternative was not solved, with the status of its solve, and
  exits with a non-zero code. A run with some of its alternatives ends as
  before. The results record what was asked for and what failed:
  `/mga/@requested_alternatives` and `/mga/@failures`.

- **MGA and SPORES keep the user's constraints on the investment model.**
  Both built their master without the `custom_constraints` whose target is
  the investment model, so the cost-optimal plan they started from and
  every alternative ignored them. A case whose constraints fix the first
  years' history had an MGA optimum of 1.377e10 $ against the master's
  9.376e10 $. They are now built with them, as the master is.

- **Candidate technologies get the risk coefficients of the Risk &
  Resilience Workbench.** The Workbench computed one coefficient per
  element location for each entry of the Studio's technology catalogue and
  saved none, so every technology kept 1.0. Apply now gives each candidate
  technology and battery technology of each system one coefficient per
  node, from the hazards at the node and the technology's component type,
  also where no unit of that type exists, as GenX and temoatools derate new
  capacity by the zone it is built in. The project saves them and the
  master uses them. In a 136-bus system its 8 technologies got 17 values
  each, from 0.990 to 0.996.

- **The expected annual loss of the Risk & Resilience Workbench follows its
  documented formula (RISK-16).** With three return periods, the loss of the
  second level was counted with the first interval's annual probability
  (`1/RP_1 - 1/RP_2`, so that interval counted twice), and the events rarer
  than the last return period were left out. Each level's loss now counts
  with `1/RP_k - 1/RP_{k+1}`, and the last with `1/RP_K`.

- **A hazard query that fails is no longer taken as an intensity of zero.**
  The hazard fetchers of the Risk & Resilience Workbench gave an intensity
  of zero to a location whose query failed, wrote that zero to the cache, so
  the location was never asked again, and said it in the log at debug level
  at most; the screening gave a hazard without data the level "very low". In
  a 136-bus system the wildfire service rejected the 194 queries and the
  hazard entered the assessment as zero everywhere. A failed query now
  leaves its location without data and out of the cache, and the hazard map
  lists the locations left out (`metadata["failed_nodes"]`). A source that
  gives data for no location raises `HazardDataError`. The Workbench names
  the hazards without data, each with its error, before it assesses; the
  hazard data table says how many of the locations asked have data, and the
  intensity heatmaps leave the cells without data empty. Hazard cache files written by
  earlier versions are not read, so the data are downloaded again once.

- **The AC power flow verification (`power_flow_mode: dcopf_ac_verify`)
  runs on networks with more buses than nodes and on networks with
  islands.** It read the demand, which is held per node, with the bus index,
  so on any network with more buses than nodes every checked hour ended
  with a `BoundsError`, reported as a warning while the run went on. Each
  bus's scheduled injection is now what leaves it over its branches in the
  DC solution, plus its half of their losses under the DC loss model: the
  right-hand side of the dispatch's bus balance. Load shedding, electric
  vehicles, converters, electrolyzers and pumping, which the verification
  left out, are in it; reactive demand is taken on the load served at each
  bus. The verification also held the whole network on the system's slack
  bus, and its Jacobian was singular when the network had islands; every
  island now has its own reference, the bus with the most dispatchable
  capacity. In a 320 h unit-commitment dispatch of a 136-bus system with
  three islands, none of the 362 hours could be checked; all 362 now
  converge, with mean losses of 11.8 to 14.5 MW per window.

- **A rolling-horizon window that starts inside a fuel supply period no
  longer gets a new quota for it.** The supply limit of a fuel source and
  the capacity of a transport route are set per primary-energy period
  (`primary_energy_resolution`, 24 h by default), and a period's quantity
  may be taken in any of its steps. Each dispatch window counted its periods
  from its own first step, with a whole quota for each. With windows whose
  kept steps are not a multiple of the period (48 h windows with 6 h of
  overlap keep 42 h), a window could take its second day's quota within the
  kept steps and the next window, which starts at hour 42, had another whole
  day's quota from there on: 48 h of supply every 42 h. The year's results
  also counted the kept share of each period's total (18/24 of that second
  day) instead of what was bought in the kept steps, so the tanks held fuel
  that was neither reported nor charged. The periods are now those of the
  calendar, a window that starts inside one receives the supply and route
  quota the previous window left of it (`period_quota_carry`, passed between
  windows like the tank levels and the fuel in transit), and purchases,
  shipments and their costs are those of the kept steps. Windows whose kept
  steps are whole periods (the defaults: 48 h windows, 24 h overlap, 24 h
  periods) have the same periods and limits as before. In a test with 48 h
  windows keeping 42 h, a source and a route of 24 a day, each pushed to
  deliver as much as it can, deliver 24 in each calendar day. In a 320 h
  dispatch of a 136-bus system with those windows, the fuel reported as
  bought differed from the fuel burnt, used and left in the tanks by up to
  5,342 t (diesel, 16,140 t burnt); the two now match for every fuel, and
  the run with N-1 security costs 2.05 M$ more than the one without it
  (it came out 1.98 M$ cheaper).

- **`esfex add-solver` and `remove-solver` no longer end with a
  segmentation fault when Julia runs several threads.** They ran `Pkg.add`
  and `Pkg.rm` inside juliacall's Julia, which runs `JULIA_NUM_THREADS`
  threads without Julia's own signal handling: with `JULIA_NUM_THREADS=4`,
  `esfex add-solver cbc` ended the process with SIGSEGV before installing
  anything, and `esfex remove-solver cbc` ended the same way. They now run
  Pkg, and the import that checks the solver loads, in a separate `julia`
  process, the Julia juliacall runs, on the same depots, as a first
  install does since 0.4.5. With 4 threads, CBC
  installs, is removed and installs again, and ESFEX then loads it.

- **Documentation that said what the code no longer does.** Corrected
  against the code: with quadratic losses each solve of the successive
  linearisation is one SCOPF pass, whose limits stay for the next
  (`dc-power-flow.md` named the loss repair); a Benders run prices the
  curtailment over its limit, as the monolithic master
  (`capacity-expansion.md`); a YAML file does set a reservoir's minimum
  release, cascade and head factor (the configuration reference said it
  could not); `throughput_degradation_cost` needs no positive value, and a
  battery may charge and discharge in the same step only where the nodal
  price is negative (BAT-6); the sensitivity analysis reads `inv_gen_total`
  and `inv_bat_total` from the results in MW, and a KPI with a failed
  evaluation gets NaN indices (the tutorial said zero indices and a large
  replacement value).

- **Two notices that were missing.** A file with
  `enable_primary_energy: false` whose systems declare
  `primary_energy_sources` or `fuel_entry_points` loaded without a word,
  and the run burned fuel without the limits the file states. The load now
  warns of it and names each system with its number of fuel sources and
  entry points: no fuel availability, import, storage, transport or
  non-electric demand is modelled, and generators pay their own
  `fuel_cost`. In the log's digest of the master's diagnostics, the lines
  of paid slacks and of binding operation families showed four items and
  stopped: they now end with `(+N more)`, as the line of policy constraints
  did.

- **The initial RE share counts the renewables the first year has in
  service.** It took every existing renewable unit at its `rated_power`: one
  past its `life_time`, which the master and the dispatch retire, still
  counted, and a unit counted the power it had when new. The share is the
  anchor of the first year's growth cap and, in a myopic run, year 0 of the
  RE target path, so both stood too high. It now takes the power the dispatch and the master's
  days give an existing unit: nothing past its lifetime (a unit the master
  may keep by life extension included, as in the master's own count of the
  existing renewables) and `rated_power` shrunk by `degradation_rate` at the
  unit's age. On a test system with 80 MW of demand, 40 MW of hydro past its
  lifetime and a share that may grow 10 points a year, the share started at
  50 % and the master built 48 MW of wind in the first year; it starts at 0
  % and builds 8 MW. A case with no renewable unit past its lifetime starts
  at 4.21 % instead of 4.25 %.

## [0.4.5] — 2026-12-18

### Highlights

- **Projects from PyPSA and OSeMOSYS.** A PyPSA network or an OSeMOSYS
  model becomes an ESFEX project (File → Import from Another Tool...,
  `esfex import pypsa` and `esfex import osemosys`, `esfex.api.importers`).
  Where the two models differ and more than one translation is reasonable,
  the choice is an option of the import.
- **ESFEX for agents and scripts.** `esfex mcp` serves the `--json`
  commands, the Grid Builder's steps and the importers to AI agents over
  MCP, with runs as jobs. `esfex grid` runs the Grid Builder's steps
  without the Studio.
- **The single-line diagram is an editor.** Units, busbars, transformers,
  converters and lines are added and edited in the diagram as on the map.
- **Smaller models that solve.** As in PyPSA, the models work in $, the DC
  flow holds Kirchhoff's voltage law on cycles without voltage angles, and
  a variable exists only where it can be non-zero. The master decides each
  candidate once per node and each corridor with one variable, and HiGHS
  solves it by interior point without crossover. Investment zones decide
  the candidates of several nodes together: a number of zones formed by
  k-means, as PyPSA-Eur's clusters, or zones set by hand for a system in
  the Studio.
- **The master's own operation is in the results.** Its operation on the
  days it models is written under `master/` of the results file, in the
  dispatch's layout, and every row of the master and the dispatch has a
  name.
- **The Grid Builder and the demand forecast.** The voltage floor defaults
  to 30 kV, GridFinder is no longer a source, the network is built from the
  lines whose voltage the data states, and a forecast cell's demand is
  shared among the nodes whose people live in it.
- **A database of converter stations and HVDC links** (726 assets, ODbL
  1.0), each fact with its primary source. No part of ESFEX reads it yet.
- **Results differ from 0.4.0.** The RE growth cap is measured on demand,
  a battery's maximum SOC is a firm limit in the dispatch, life extension
  of existing units is off unless chosen, build limits hold on the
  capacity in service, and a fuel route ships what each hour needs. See
  *Changed* and *Fixed*. Configuration keys removed since 0.4.0
  (`penalties.soc_violation`, `penalties.transfer_margin`,
  `dc_power_flow.pwl_loss_segments`, `pwl_loss_segments_master`) are
  reported as unknown keys or read with a warning and ignored.

### Added

- **Units, busbars, transformers, converters and lines can be edited in
  the single-line diagram.** With **Generator**, **Storage** or
  **Electrolyzer** chosen in the toolbar, a click on a busbar connects a
  new unit to it, whatever its voltage, with the busbar's node and map
  coordinates (no low-voltage bus or step-up transformer is added, unlike
  on the map). With **Bus**, a click in a substation adds a busbar to it,
  at its coordinates; a click outside every substation switches to the
  map for one click at a new substation's place and comes back to the
  diagram with its busbar selected (a busbar with nothing connected is now
  drawn as a substation, with its name, not as a line junction). With **Transformer**, **AC/DC Conv.** or **Freq.
  Conv.**, a click on a busbar and then on another busbar of the same
  substation (outlined) joins them: a transformer's from (HV) end is the
  higher-voltage busbar, an AC/DC converter joins an AC and a DC busbar.
  With **Line**, a click on a busbar and then on a busbar of another
  substation at the same voltage and current type (outlined) joins them
  with the map's default 100 MW line, straight on the map with the
  straight-line length until a route is traced. A right-click on an
  element opens the map's menu (Duplicate, Copy and Paste attributes,
  Delete); a unit's also has **Move to another bus**, and a transformer's,
  converter's or line's **Move end** for each end, which connects that end
  to another suitable busbar of its substation (a line keeps its length
  and route). The diagram is drawn again after each change at the same
  zoom and in the same open substation, and Ctrl+Z undoes it. The other
  drawing tools stay map-only. Deleting a busbar that carries elements now lists them by kind
  with their number and asks first, on the map, in the Element Tree and in
  the diagram; a duplicate made from a right-click menu can be undone. A
  click on a line or a converter in the diagram now opens its form, and a
  converter whose two buses are in two nodes is drawn, as a transformer
  already was.

- **A database of converter stations and HVDC links ships with ESFEX**
  (`src/esfex/assets/infrastructure/`, ODbL 1.0). It holds 726 back-to-back
  stations, variable-frequency transformers, HVDC links and their converter
  stations, with 3,071 facts: ratings, voltages, frequencies, lengths by
  kind (overhead, submarine, underground), commissioning dates and dated
  status. Each fact cites a primary source (an operator, regulator,
  government or manufacturer) with its page or table, a quote of at most 25
  words and the date it was checked. It ships only when a reader who did
  not see its value read the same from the source. The database is a
  Frictionless Data Package; `DATA_SOURCES.md` gives its licence and
  attribution, and `scripts/infrastructure_db/README.md` the extraction and
  the checks. No part of ESFEX reads it yet.

- **An MCP server for AI agents: `esfex mcp`.** An agent's client (Claude
  Code, Claude Desktop, an IDE) starts it over stdio and calls the
  `--json` commands as tools: `info`, `validate`, `summary`, `run`, the
  Grid Builder's steps and the PyPSA and OSeMOSYS importers, each
  returning the command's document with the same schema and error codes.
  Runs, the Grid Builder's fetch, build, demand and availability steps and
  the imports are jobs: the tool returns at once, `job_status` gives the
  state, the log's last lines and the document when the job ends,
  `cancel_job` stops it; a job keeps its files in `.esfex-mcp/jobs/` and
  outlives the server. The server reads and writes only under its `--root`
  folders (default: the folder it starts in) and starts neither Julia nor
  Qt itself. Needs `pip install "esfex[mcp]"` (the official MCP SDK,
  `mcp>=2.3`); see "Using ESFEX from Scripts and Agents", "The MCP
  Server".

- **OSeMOSYS models import as ESFEX projects (File → Import from Another
  Tool..., `esfex import osemosys`, `esfex.api.importers`).** otoole,
  OSeMOSYS's own reader, reads a MathProg data file, a CSV folder or an
  Excel workbook (with OSeMOSYS's standard parameter list or the model's
  own), and its electricity part is translated by one rule per element:
  each region is a system and each electricity fuel a node; a technology
  from one electricity fuel to another is a line when it works both ways
  and a loss stage when it works one way (its two fuels are one node, the
  demand after it divided by its efficiency); `TradeRoute` joins the
  regions. Timeslices become the 8760 hours of each year from OSeMOSYS's
  own seasons, day types and daily brackets (or an hour map), each keeping
  its energy. `ResidualCapacity` gives existing units, one per step of its
  trajectory, retired by age when the step ends; where OSeMOSYS may build,
  a candidate technology of the master. A fuel's price and CO2 come from
  the technologies that supply it. Electric storage is a battery, storage
  charged with water the reservoir of its plant. The CO2 price and cap,
  the RE target, the reserve margin and the capacity limits are the
  system's; yearly investment limits are custom constraints of the master.
  What has no ESFEX counterpart (other sectors, activity limits, ...) is
  named in the report with a reason code, and every friction point is an
  option of the window, the command (`--options`) and the API, with
  `--inspect` to see them first. The MCP server has `osemosys_inspect` and
  `osemosys_import`. `otoole>=1.1.5` joins the dependencies. See
  "Importing an OSeMOSYS Model".

- **A wind farm's observed capacity factor corrects its weather profile.**
  Reanalysis wind misses the speed-up on the ridges and capes where wind
  farms stand, and gave real farms 4-8 % against about 30 % produced. The
  `availability_generator` plugin takes the observed annual capacity
  factor of a wind generator (`--annual-cf farm=0.30`, the *Observed CF*
  column of the Studio's dialog, `annual_cf=` in Python) and multiplies
  the hourly wind speed by the one factor that gives it over the generated
  years. As in Renewables.ninja's calibration, the correction is on the
  wind speed, so the weather's hourly shape is kept; it is one factor, the
  speed-up of the site, not Renewables.ninja's scale and offset, whose
  scale was fitted where reanalysis overestimates the output. Needs the
  `open_meteo` or `nasa_power` source.

- **PyPSA networks import as ESFEX projects (File → Import from Another
  Tool..., `esfex import pypsa`, `esfex.api.importers`).** A netCDF, HDF5
  or CSV-folder network becomes an `.esfexp` project: each electric bus a
  node, loads its demand, generators units with their availability and,
  where PyPSA may extend them, candidate technologies of the master;
  storage units batteries or reservoirs, a store with its charging and
  discharging links a battery, lines and transformers with their impedance
  on ESFEX's base, AC/DC links converters and HVDC links a DC line between
  two converters, and the CO2 limit the CO2 budget. PyPSA's periodic costs
  become the overnight costs whose annuity equals them. Where the two
  models differ and more than one translation is reasonable (27 friction
  points: the non-fuel O&M, the CO2 price, the discount rate, lifetimes,
  ESFEX's policies, the time step, the investment period or scenario, the
  carriers' type and fuel, installed capacity, ages, unlimited bounds,
  unit commitment, pumped hydro, depth of discharge, losses, line rating,
  investment zones) the choice is the user's: the import window shows each
  one with a starting value from the network or ESFEX's defaults, the
  command reads them from `--options FILE`, and `--inspect` says what a
  network holds and which points concern it. The report names every
  element not imported or translated with a difference, with a reason
  code, and every setting written (user guide, "Importing a PyPSA
  Network"). `h5netcdf` joins the dependencies: once h5py is loaded, the
  netCDF4 library cannot open a file.

- **`non_fuel_om_adder` (per system, default `true`) switches off the
  non-fuel O&M the loader adds to gas, fuel oil, diesel and biomass
  units.** The 60, 55, 60 and 20 $/MWh were added even to a unit with
  explicit costs, which charges part of them twice for a system whose
  costs are already complete, such as an imported PyPSA network.

- **`max_annual_investment: null` switches the master's annual investment
  budget off.** There was no way to have no budget: a configuration that
  wanted none wrote a huge number (1e15), and the master still built one
  budget row and one slack per year, whose bound HiGHS reported as
  excessively large; the interior point of a 136-bus master started
  with a dual objective of -1.3e15. With `null` neither is built, as for
  the dispatch's `max_annual_operating_cost` and as PyPSA builds a global
  constraint only when one is given. The default stays 20e9. Systems
  merged into one master sum their budgets; when one of them sets `null`
  the merged master has none (a warning names the systems that set one).
  The Studio shows 0 as Off. Julia: `max_annual_investment = Inf`,
  `has_budget(input)`.

- **CI runs the `julia`-marked Python tests.** They build and solve the
  models (dispatch, master, Benders, a whole run) and never ran in CI: a
  change that broke a model passed it. A new job, `test-julia`, runs them
  on Python 3.11 with `-n logical` on every push and pull request, in
  parallel with the others, and the build (so the PyPI release) waits for
  it. On a machine the size of a runner (4 CPUs, 16 GB) they take about 6
  minutes after Julia is installed and peak near 8 GB.

- **The tests run in parallel with `pytest -n` (pytest-xdist, now in the
  `dev` extra).** On a 40-core workstation the suite without Julia takes
  about 2 minutes with 8 workers instead of 10.5 in one process, and the
  `julia` tests 5.6 instead of 8.6 with 4 workers. Two things stopped it:
  a test parametrized over a set collected its cases in a different order
  in each worker, and XGBoost started a thread per core in every worker
  (a 0.9 s training took 170 s); the cases are now sorted and a parallel
  run sets `OMP_NUM_THREADS=1` for its workers (testing guide, "In
  Parallel"). CI runs its test job with `-n logical`, one worker per CPU
  of the runner, after loading ESFEX's Julia module once.

- **The master's operation on the days it models is kept and written
  (`master/` of the results file, `master_solution["operation"]`).** The
  master plans with a few days per year (the representative and critical
  days, or the TSAM periods), each standing for some days of its year;
  its plan, costs, RE share and curtailment limit come from its own
  operation on them, which no output kept: only its investments,
  retirements and capacities were. A `development` run, also with
  `master_only`, now writes it under `master/` in the dispatch's layout:
  per unit and node, `(num_nodes, steps)` with the year's days one after
  another, in `master/year_YYYY/` the groups `generation/` (existing
  generators and the candidate technologies, `Investment <technology>`
  as in the dispatch), `battery_charge/`, `battery_discharge/`,
  `battery_soc/`, `reservoir_level/`, `reservoir_spillage/` and
  `reservoir_pump/`, and the datasets `curtailment` (existing and
  candidate renewables, as the curtailment limit counts it), `loss_load`
  and `demand`; `master/days/` gives each day's year, first step, steps,
  weight (days of the year it stands for), kind (representative,
  critical, period) and date. `Orchestrator.master_solution["operation"]`
  holds the same arrays after `run(master_only=True)`. A stochastic master
  writes one group per scenario; a myopic run, each year from its own
  master, written with the year's checkpoint (a resumed run keeps the years
  it restores). Not under Benders (its days are subproblems solved apart)
  nor MGA. Julia: `extract_master_operation(model, input)`. On a 136-bus
  system with 15 days a year, about 18 MB a year in `master_solution` and
  9 MB in the results file. `esfex.solve_master()` returns it too.

- **Investment zones: the candidates of several nodes decided together
  (`master_problem.investment_zones`, a system's `investment_zones`).**
  Deciding each candidate once per node (see Changed) leaves one case open:
  many nodes of one uncongested area that hold the same candidate with like
  data, whose builds are again copies of one decision. An investment zone is
  a set of nodes of one synchronous area of one system, and its nodes with
  room for a candidate form one site: one build per period, one capacity in
  service and one dispatch variable, shared among the nodes by their build
  limits. The zone's limit is the sum of its nodes' limits, and its
  availability profile, costs, efficiencies, lifetime and degradation rate
  are their share-weighted means: the rule by which PyPSA aggregates the
  generators of a cluster of buses (`p_nom_max` summed, the rest
  capacity-weighted). A limit other than the one that sets the shares (the
  energy of a battery technology) is the largest build that leaves every
  node within its own, and offer curves that differ become the merit order
  of their segments. The network is not aggregated: each node receives its
  share on its own buses and the lines keep their limits; in the dispatch
  each node's share is a unit with that node's own profile. Zones are given
  as a number, as lists, or both. `master_problem.investment_zones: N`
  shares N zones among the synchronous areas of each system by demand, at
  least one each (`1` = one zone per area), and groups the nodes of an area
  by k-means on `nodes.node_coordinates` weighted by demand, the two steps
  of PyPSA-Eur's `cluster_network` (`n_clusters`, `kmeans`). A system's own
  `investment_zones` are lists of its nodes (index or name), checked when
  the configuration is read and against the synchronous areas when the run
  starts; they take the place of the automatic zones in that system. The
  virtual node of a development zone joins no investment zone. The default,
  0, keeps every node alone. The Studio has the number among the master's
  settings and edits a system's own zones: the system form says where they
  come from (automatic, none or by hand) and, with zones by hand, each
  node's form sets its zone, for one node or several at once, among the
  zones of its synchronous area. The project is saved with one list of node
  names per zone, and the validation reports a zone that lies in two
  synchronous areas. Five-year master of a case of 136 nodes (132 of them in
  one area; Gurobi's barrier and HiGHS's HiPO without crossover, several
  solves at a time, so the times are indicative): per node, 1,894,800
  variables, Gurobi 1501 s, and HiPO stagnates at a relative gap of 7·10⁻⁶
  after 210 iterations and 33 min; with 32 zones, 1,343,110 variables,
  Gurobi 169 s, HiPO optimal in 181 iterations and 615 s, cost +0.0002 %;
  with 12 zones, 1,235,710 variables, Gurobi 74 s, HiPO optimal in 185
  iterations and 337 s, cost +0.0002 %; with 4 zones, 1,192,750 variables,
  Gurobi 34 s, HiPO optimal in 176 iterations and 428 s, cost +0.0009 %;
  with one zone per area, 1,187,865 variables, Gurobi 40 s, HiPO optimal in
  158 iterations and 231 s, cost +0.049 %.
- **The step of the reservoirs' mid-term run is a setting:
  `temporal.mid_term_resolution_hours`.** The year's mid-term run, whose
  reservoir levels the rolling windows follow, works on daily means by
  default (24 h, as Dispa-SET's). Daily means do not show a peak within
  the day, and the windows then cover that peak with other units rather
  than fall below the schedule. The step is now the user's: in the YAML,
  with `esfex run --mid-term-resolution HOURS`, or in the Studio's
  Global Settings (Temporal, "Mid-term Resolution (h)"). With `1` the
  run is hourly and schedules the water for those peaks, at a longer
  solve: in the two-node test, 48 h windows on the daily schedule burn
  1.5 GWh of diesel and cost 0.27 % more than the year solved at once;
  on the hourly schedule they burn none and cost the same as it. The
  step is counted in whole steps of `resolution_hours` and is never
  below it; the log line of the mid-term run gives the step used. The
  case summary of `esfex validate --json` and `esfex run --json` has it
  as `horizon.mid_term_resolution_hours`.
- **The Grid Builder without the Studio: `esfex grid`.** The wizard's
  steps run from the command line and from Python on a project folder
  (the `config.yaml` the Studio saves): `esfex grid fetch` downloads the
  grid of a region given as a country code (Natural Earth 1:10m, downloaded
  once), a GeoJSON file or a box; `build` places the nodes and builds the
  network; `demand` forecasts each node's demand and splits it among its
  buses; `availability` writes the generators' profiles; `export` packs
  the project into an `.esfexp`. Each takes `--json` (schemas
  `esfex.grid-<step>/1`) and reports what to do when a step cannot run.
  `esfex.api.grid` has the same steps for scripts and agents. The demand
  step's logic moved out of its widget into `grid_demand`, which the
  wizard now calls too; it needed a widget and a running event loop
  before.

### Changed

- **The RE growth cap is measured on demand.** `max_annual_increment` capped
  the growth of renewable generation as a share of total generation, which
  the model decides: energy lost in the lines raised the cap, so wherever
  the cap bound the master lost energy it did not need to. On one case (one
  year, piecewise line losses), 3,492 of the 4,249 MW·step the lines lost
  were beyond their flows' losses, and the repair round solved the master
  twice (245 s + 123 s, 0.42 % apart); with the RE target alone there was
  none. The cap now holds renewable generation to the previous year's share
  of demand plus `max_annual_increment` × demand (RE-3b), the base of GenX's
  energy share requirement and of the renewable shares of PyPSA-Earth and
  Switch. Demand is data, so the cap's later years in a multi-year master
  are exact too (they took generation to grow like demand). The starting
  share was already usable renewable energy over demand; a myopic year now
  measures its cap from the renewable share of demand the year before
  achieved, `re_demand_share_by_system` in the master's results. The RE
  target stays a share of total generation. On the same case the master
  solves once (355 s instead of 479 s) with no energy lost beyond the loss
  curve. Load shed no longer lowers the cap either: where only new
  renewables above the cap could serve the load, the master exceeded the cap
  at `re_cap_penalty` less the room its own generation gave (3.4 TWh); it
  now sheds that load, at the same price per MWh (3.45 TWh, objective 36.56
  instead of 38.86 billion $).

- **The master's fuel block exists only where each fuel can be.** Each
  representative day built every fuel at every node, and each unit's and
  candidate technology's fuel at every node, as the dispatch did before it
  learnt what each node does with each fuel. The master now uses the
  dispatch's rule: a fuel's balance where it reaches (a tank, a route end, a
  unit or a candidate's site that burns it, a non-electric demand), its
  level where there is a tank, its coverage where it is burnt; a candidate
  burns fuel only at the nodes of its sites. The master builds tanks only
  where one is configured and route capacity only on the routes, so no build
  needs another node. A tank's starting share (`initial_level`, 0.5 by
  default at every node) also counted as a tank at nodes without one, in the
  master and in the dispatch windows; a share of no tank is now no level. On
  a case of 136 nodes (7 fuels, 8 days of 24 h) the fuel block added 746,439
  rows and 1,409,686 columns to the master, now 292,287 and 288,527, with
  the same optimum. Presolve had removed them already, so the solver's model
  and its barrier time (63 s) are the same; the time outside the solver
  (building the model, writing its LP file, reading the results) fell from
  162 s to 134 s.

- **A battery's maximum SOC is a firm limit in the dispatch
  (`penalties.soc_violation` removed).** The SOC could exceed
  `soc_max` × capacity through a slack priced at `soc_violation`
  (10⁶ $/MWh), one per battery, bus and step. The master holds the limit
  firm, as PyPSA (`max_hours`) and GenX do; the dispatch now does too
  (BAT-4b), and the energy a window starts with, from `soc_initial` or the
  previous window, is clamped to `soc_max` × capacity (it was clamped to
  the capacity), so the limit can always be met: no row forces a battery
  to charge, and without charging the SOC only falls. A `soc_max` below
  `soc_min` counts as `soc_min`, as in the master. The slack was never
  used, but it made the row two columns that presolve keeps instead of a
  bound on the SOC. On a 136-bus system with a battery at every bus, over
  26 years of hourly dispatch, its cost summed to about 10⁻⁹ $ a year; the
  mid-term reservoir schedule of one year solved in 59 s instead of 132 s
  with the same optimum, and a 48-hour window 5 % faster. A configuration
  that still sets `penalties.soc_violation` loads, and the key is reported
  as unknown. `soc_violation_cost` in the results keeps the end-level
  shortfalls of batteries (BAT-5) and reservoirs (HYD-7).

- **Reservoir rows are HYD-1 to HYD-7, the sections of the reservoir
  formulation.** The constraint catalog numbered them RES-1 to RES-10 on
  its own (its RES-1 was the initial level, the formulation's RES-1 the
  water balance), and the reserves used RES-1 to RES-3 as well. The
  reservoir formulation, the catalog and the `code` column of the master's
  diagnostics now use HYD- with the formulation's numbers (water balance
  HYD-1, level band and pump limit HYD-2, initial and end level HYD-3,
  minimum release HYD-4, cascade HYD-5, head limit HYD-6, mid-term
  schedule HYD-7); RES- is the reserve only.

- **A transmission corridor has one investment variable in the master.**
  It had one per direction, held equal by a symmetry row (`trans_sym_*`,
  TXN-1), each with its own capacity state, definition row and cumulative
  limit. One variable now stands for the corridor, keyed by its two buses
  with the lower first, as a line has one capacity in PyPSA; its room is
  the smallest `transference_invest_max` of the ends that allow investment
  (`corridor_invest_room`). The plan and its cost do not change. What does:
  - Results: the `transfer_investment` dataset holds one row per pair of
    nodes and the `investment_transfer_investment_{i}_{j}` attributes one
    key per pair, with `i < j`. A corridor with investment at both ends
    was written twice, once per direction, and a development zone's
    interconnection was keyed from the zone. A script that added the two
    directions of a corridor counted its build twice and now reads it once.
  - Custom constraints: `transfer_investment` names a corridor by its two
    buses in either order, and with `all` on both buses counts each
    corridor once (a corridor with investment at both ends counted twice).
  - Capacity adequacy: what is built on a candidate corridor with
    investment at one end only counts in both directions, as it carries
    flow both ways (it counted from the investing end only).
  - Log: the investment table shows a corridor's MW at both its nodes and
    once in the total (the total counted it twice).
  - MGA normalises a corridor's build by its room (it used
    `transference_invest_max` of the first bus).
  - The symmetry rows, `add_transmission_symmetry_constraints!` and the
    `transmission_symmetry` family of the master's binding report are
    gone; `corridor_can_gain` is now `corridor_invest_room`.

  On a 136-bus system where every line may be expanded, over 26 years, the
  second direction took 0.2 % of the master's variables and of its rows.

- **Fuel and RE-share variables exist only where they can be non-zero.**
  The fuel block created a route flow for every fuel on every route, and a
  consumption and a shortfall of every fuel for every sector at every node;
  the master created a build variable for fuel storage, route capacity and
  electrolyzer power at every node, route and bus. Where a route does not
  carry the fuel, a sector does not demand it at a node, or there is no room
  to build, those variables were in no constraint or held at zero, and the
  consumption had no upper limit. They are no longer created
  (`pp_transport_*`, `pp_ne_*`, `pp_ne_short_*`, `hr_ne_*`,
  `fuel_storage_inv_*`, `fuel_transport_inv_*`, `elz_inv_*`), nor the rows
  that only held them at zero. A master built without representative days
  kept an unconstrained `re_ratio` variable per system and year; its ratio is
  now 0. A model with data everywhere is the same model as before, and one
  with gaps reaches the same optimum with fewer variables. The results keep
  every node and route, with zeros.

  For code that calls the Julia API: `build_primary_energy_variables!` takes
  the period demand (`prepare_fuel_data`) as a fourth argument. In
  `PrimaryEnergyVariables`, `fuel_transport_periodic` holds a
  `DenseAxisArray` over the routes that carry the fuel and the three
  non-electric containers hold `SparseAxisArray`s; a fuel without a route,
  or a fuel and sector without demand, has no entry. `MasterFuelVariables`
  holds index => variable for the nodes, routes and buses with room.

- **Static reserve exists only where a node requires it.** A node requires
  static reserve in a step through its own `nodes.reserve_static` or,
  without one, through `reserve_static_default_ratio` of its demand in that
  step. Where neither gives a requirement (a zero ratio, or a node without
  demand), the dispatch, the master's days and the Benders subproblems
  still created the reserve held and its shortfall, and pinned both to zero
  with two rows; a system that required no reserve also got its share
  variable, in no row, and a headroom row that repeated the capacity limits
  of its units. They are created where the requirement is positive, as the
  dynamic reserve's are. A model in which every node requires the reserve
  at every step does not change: with its 15 % requirement, the master, the
  mid-term schedule and the dispatch windows of a 136-bus system are
  written as before, to the last byte. Without a requirement, that system's
  master loses 29 % of its columns and 15 % of its rows, and its mid-term
  schedule and dispatch windows 14 % and 7 %, with the same optimum. The
  results keep their node × step series, zero where nothing is required.
  For code that reads the model: `reserve_static` and `reserve_static_loss`
  of `PowerSystemVariables` are `SparseAxisArray`s, like `reserve_dynamic`
  (`node_hour_term` and `node_hour_values` read them),
  `create_day_ps_vars!` takes the day's demand, and
  `add_reserve_constraints!` returns the rows of the systems and steps that
  require a reserve.
- **The master's days and the dispatch create no variable that is in no
  constraint.** Each representative day of the master, and each Benders
  subproblem, created a status variable per unit, bus and step, fixed at 1,
  and an RE shortfall slack per node and step with its price. Neither was
  in a constraint: a day commits units with its own variables, and the
  master's RE target is annual, with its own slack. A dispatch without an
  RE target created the slack per node and step too. They were 24 % of the
  columns of a one-year master of a 136-bus system and 6 % of those of its
  dispatch windows; they are no longer created. The optimum is the same,
  and the solver's presolve already dropped them, so what is saved is the
  building of the model, not its solve. The sensitivity module's objective
  group `op_fre_penalty` went with the slack.
- **A run keeps one year's hourly results in memory, not every year's:
  `run()` returns each year's totals and decisions.** Each dispatched year
  is written to the results file as it ends and the run does not read it
  again, but the list `Orchestrator.run()` returns held every year's hourly
  arrays until the run was over, so the memory of a run grew with each
  dispatched year (in a 136-bus system, every year by about 30 % of what
  the process held when the dispatch began). A year's hourly results are
  now dropped from memory once the year is in the file. The returned
  `YearResults` keep the scalars (`objective`, `re_penetration`,
  `emissions`, `load_shed`, ...), `investments`, `retirements`,
  `cost_breakdown` and the loss-repair bounds; their arrays read `None`,
  the new `arrays_released` is `True` and the new `results_file` names the
  HDF5 file that holds them (`esfex.load_results(results[0].results_file)`).
  **A script that reads hourly arrays from the returned list** passes
  `keep_arrays=True` (`Orchestrator.run`, `esfex.run`), which keeps them as
  before, or reads them from the file. `esfex.solve_dispatch` (one year)
  returns its hourly results as before, the `post_year` plugin hook still
  gets each year whole, and `post_simulation` gets what `run()` returns.

- **Without an RE target the master builds no RE-target row
  (`target_re_penetration: 0` with `min_annual_increment: 0`).** The yearly
  step of the target path is clamped to the minimum and maximum increments,
  so a target of 0 with a minimum increment of 0 held every year at the
  starting share: the master built one `re_target_s{s}_y{y}` row per system
  and year over every generation variable of the year, and a share below
  the starting share paid `FRE_penetration_loss`. Now nothing is asked:
  the path is 0, the row and its slack are not built and the master's
  share is free. A target above 0, a minimum increment and
  `re_target_override` work as before. On a 26-year master of a 136-bus
  system whose rows never bound, HiGHS' interior point reaches the same
  objective in 11 % fewer iterations.

- **Life extension of existing units is a choice, off unless it is made
  (`life_extension` on a system, a generator or a battery).** The master
  created a life-extension variable for every existing generator and
  battery past its `life_time`, with one row per time step that ties the
  unit's output to it, and there was no way to switch it off: a case that
  does not extend lives could only price the extension out with
  `life_extension_cost_factor`. On a 26-year master with 192 time steps
  per year and several hundred unit and bus pairs past their lifetime by
  the last year, those rows were 41 % of what HiGHS's presolve left, the
  factor of the interior point's linear system had twice the nonzeros,
  and the master took twice the time and close to three times the memory
  it takes without them, for the same plan: not one MW was extended. A
  system now has a switch, `life_extension` (off by default), and each
  generator and battery its own `life_extension`, which overrides the
  system's when set. A unit that may not be extended retires at its
  `life_time`, as the dispatch alone
  already retired it and as a PyPSA component does at `build_year +
  lifetime` (GenX flags each resource, `Can_Retire`, `Can_Retrofit`); it
  has no life-extension variable, holds no capacity from that year on and
  pays its `decommissioning_cost` then. The days of those years hold
  nothing of it either: no output, no commitment, no reservoir and no
  state of charge (`generator_in_year`, `battery_in_year`), where a unit
  out of service kept its variables under rows with a zero capacity. Its
  water is not modelled, as in the dispatch: with those rows a retired
  reservoir plant without spillage left its inflow no way out. **A
  configuration that relied on
  the master extending its old units must set `life_extension: true`**
  (on the system, or on those units): without it they retire, from the
  first year if their `initial_age` is already at their `life_time`. The
  run logs, before the master, how many units reach their lifetime within
  the horizon and how many MW retire or may be kept
  (`life_extension_summary`). In a multi-system run each system's switch
  reaches its own units. The Studio has the switch in the system form and
  the choice (as the system, yes, no) in the generator and battery forms.
  The candidate cost that prices an extension, and the warning of a free
  one, apply only to the units that may be extended.
- **HiGHS's interior point solves the master on the augmented system.**
  HiGHS's interior point (HiPO) writes the Newton system of each iteration
  as the normal equations or as the augmented system, and picks one from an
  estimate of the work. On a 26-year master decided per node (10 million
  columns, 36 million nonzeros) HiGHS 1.16.0 picked the normal equations and
  stopped after 290 s with `cannot create std::vector larger than
  max_size()` (`Model status: Solve error`). The master's method, when the
  configuration sets none, now asks for the augmented system (`hipo_system:
  augmented`), the one HiPO is built on and the one it had picked by itself
  on the masters tried: asking for it there gives the same iterations and
  objective (one year with 12 zones 16.7 s against 20.3 s, and 60.5 s on the
  normal equations; five years 320 s against 322 s). A `hipo_system` written
  in `solver.options` or in `master_problem.solver_options` stands, and a
  HiGHS older than 1.12, which has no HiPO, does not get the option.

- **HiGHS solves the monolithic master by interior point without
  crossover.** HiGHS's own choice for an LP is the dual simplex, and ESFEX
  left it in place for every solve. On the master of one case it finds no
  feasible point in an hour for one year decided per node (379,000
  variables) or for five years with 12 investment zones (1.24 million),
  which the interior point solves in 152 s and 354 s; one year with 12 zones
  takes 21 s against 87 to 105 s. A HiGHS monolithic master whose
  configuration sets no LP method now runs `solver_method: ipm` with
  `run_crossover: 'off'`, the way PyPSA-Eur and GenX solve their expansion
  LP; crossover took longer than the interior point itself (48 s, 413 s and
  2,744 s on those three masters). The dispatch windows keep the dual
  simplex, and Benders HiGHS's own choice for its master and subproblems. A
  method written in `solver.options` or in `master_problem.solver_options`
  stands (`choose` sets none); with no method set, a `run_crossover` of
  `solver.options` does not reach the master (the Studio writes HiGHS's `on`
  in every project) and one in `master_problem.solver_options` does. The log
  names the method once. The solution is an interior point, not a vertex:
  nodes or zones that tie share a build (one year with 12 zones: the same
  1,789 MW and the same dispatch cost within 1e-6, as 132 investment entries
  instead of 44). For the simplex as before: `master_problem.solver_options:
  {solver_method: simplex}`.

- **The master's binding report reads interior-point solutions.** Such a
  solution leaves a small dual on every row and a small value in every
  slack, and the report counted every row with a dual above 1e-9 as priced
  (on one master all 5568 hourly capacity rows of the technologies, where
  the simplex solution prices 5356). A row is now priced when its dual is at
  least its slack (5348 of those rows), and a slack paid when its value is
  above its reduced cost and its cost above 1e-8 of the objective: the rule
  by which HiGHS's interior point drops its last iterate to a complementary
  solution. `max_abs_dual` and `sum_abs_dual` cover the priced rows. The log
  line sums the slacks of one kind and year (the interior point shares an
  adequacy shortfall of 449 MW among 119 nodes, the simplex puts it on one);
  the results file keeps one row per slack. A constraint that is tight with
  nothing to price has a range of valid duals: the simplex reports one end
  of it and the interior point a value inside, so the report can name more
  rows and families (a master that builds no storage: the 4608 hourly power
  rows of its storage candidates read 0 <= 0, and the interior point prices
  them all where the simplex prices 176).

- **The master decides each candidate once per node.** A candidate
  technology or battery technology had its own build variable per period,
  capacity per year and dispatch variable per step at every bus of the
  master's network, with the node's data (cost, limit, profile) copied to
  each of the node's buses and a cap on their sum. The buses of one node
  therefore held copies of one decision: wherever no line between them was
  congested, neither the build nor the dispatch of one copy could be told
  from another's, so the place of a build inside its node was arbitrary and
  the copies slowed the interior-point solvers. A candidate now has one site
  per node with room for it (`candidate_sites`): one build, one capacity in
  service and one dispatch variable per site, and the node's buses take
  fixed shares of them, those of the node's demand (`demand_fraction` of its
  load buses; equal shares when none carries demand), the rule that already
  laid a node's capacity on its buses for the dispatch. The power balance,
  the reserves and the per-bus results (`tech_investment`, the cumulative
  capacities, the virtual units of the dispatch) read each bus's share. A
  node with a limit of 0 has no variable at all; it had one per period and
  per step, fixed at 0. With ample lines inside the node the plan is that of
  the node as one bus (tested); a master with one bus per node (merged
  systems) keeps its plan and loses only the variables of the nodes without
  room. Rows and variables of the candidates are named by node
  (`tech_inv_y*_t*[n]`, `cumul_tech_t*_n*`, `tech_cap_t*_n*_ts*`,
  `bat_tech_firm_y*_bt*_n*`, …). The rows `cumul_node_*` (TECH-4) and their
  families in the binding-constraint report (`tech_node_build_limit`,
  `storage_power_node_build_limit`, `storage_energy_node_build_limit`) are
  gone: the node's limit is the only one. A custom constraint on
  `tech_investment` or `bat_tech_power_investment` at a bus bounds that
  bus's share of its node's build, and a bus number outside the master's
  network is an error. A negative `invest_max_power` or
  `invest_max_capacity` of a technology or battery technology is rejected
  when the configuration is read; it made the master infeasible on the bound
  of the build. Benders and the alternatives of MGA use the same sites. A
  case of 136 nodes, one bus per node: the one-year master goes from 393,704
  to 378,960 variables and the five-year master from 1,968,520 to 1,894,800,
  both with the same optimum (5.43348793·10⁹ and 1.38019257·10¹⁰ $); HiPO
  takes 79 iterations on the first (81 before) and still stagnates on the
  second, whose 132 nodes of one area hold the same candidates with the same
  data: the case of the investment zones (see Added).
- **DC flow: Kirchhoff's voltage law on cycles, as PyPSA's, without
  voltage-angle variables.** The DC flow tied each branch to the voltage
  angles of its two buses, `pf = (S_base / x) (θ_i − θ_j)`: a susceptance of
  up to 10⁵ MW/rad beside a coefficient of 1 in every one of those rows.
  With them HiGHS's interior point (HiPO) converged or stalled according to
  the unit of the costs: a week of one case took 6 s in M$ and 27 s in $,
  and four weeks ended without a status after 455 s in $. The law is now
  written around each cycle of the network (Hörsch et al. 2018, the
  formulation and the scaling PyPSA uses): parallel branches are cycles of
  two, a network in several islands needs nothing else, and the angles are
  computed from the flows after the solve, for the `voltage_angle` result
  and the start of the AC power flow check. The same case in $, same
  objectives: a week, HiPO 26.6 → 4.2 s and simplex 13.9 → 7.6 s; four
  weeks, HiPO from no status after 455 s to 21.3 s and simplex 163 → 80 s;
  eight weeks now take 46 s with HiPO (27 iterations, as the four weeks) and
  320 s with the simplex. The time no longer follows the unit of the costs
  (the week's model solved apart: 3.9, 3.9 and 4.0 s in $, thousands of $
  and M$). The week has 22,848 fewer variables and rows (175,729 and
  298,709), and its matrix coefficients end at 2·10² instead of 10⁵. Rows
  `kvl_{c}_{t}` replace `flow_angle_{l}_{t}` and the angle reference rows;
  in the master diagnostics the family `flow_angle` becomes `kvl`, and
  `flow_zero` is a family of its own.
- **The models work in $, as PyPSA's.** The bridge used to divide every
  monetary value by 10⁶ on its way into Julia, so the models worked in M$
  ($/MWh × 10⁻⁶), and multiply the results back. With M$ a fuel cost is
  3·10⁻⁵ and a penalty 10⁻², below HiGHS's "excessively small costs"
  threshold (10⁻⁴), and its interior point then stops with status Unknown on
  a one-bus dispatch with a battery that it solves at the $ scale. The
  models now take the user's values in $/MWh, $/MW and $ unchanged, as
  PyPSA does. Nothing changes for the user: inputs and results stay in $. The
  Julia defaults keep their value in $ (VOLL 10,000 $/MWh in the dispatch,
  curtailment 20 $/MWh, …), and a budget overrun is still reported above
  1 $ (it was 10⁻⁶ M$). With the loss direction check on (off by
  default), solving the same model again starts from the basis the last
  repair round left and can end on another settled round, between the
  best one and the held directions. COST_SCALE, COST_UNSCALE,
  scale_cost and scale_cost_list leave the bridge, and DIAG_MONEY the
  master diagnostics.
- **Dispatch and master: a variable exists only where it can be non-zero.**
  As PyPSA and GenX create a variable only for the assets it applies to, the
  models no longer create, and then pin to zero with a row each: a
  reservoir's level, spillage and pumping at every generator and bus once
  one generator had a reservoir; curtailment at nodes without a variable
  renewable; dynamic reserve and its shortfall at nodes without a dynamic
  reserve requirement. CO2 emissions per node and step are an expression of
  the output instead of a variable with a defining row, and curtailment
  loses a row per node and step that its definition already implied. A week
  of one case drops from 279,049 to 198,577 variables and from 402,029 to
  321,557 rows, with the same objective. Bounds that depend on the hour (a
  solar unit at night, a scheduled outage) stay rows, as in PyPSA and GenX.
- **Solver: the DC models are built without JuMP's bridges.** Bridges
  rewrite a constraint a solver does not take natively into one it takes.
  The DC formulations (`dcopf`, `dcopf_ac_verify` and the master) are
  written in the native form of the LP/MIP solvers (linear constraints,
  bounds, integrality), so with HiGHS, GLPK, Gurobi, CPLEX, Xpress, SCIP and
  CBC they needed none: no bridge was active in a week of the case tried.
  The layer still passed the model to the solver row by row instead of in
  one piece, which took 3 s for that week with current packages instead of 1
  s, and grew with the square of the model with JuMP 1.30, MOI 1.51 and
  HiGHS.jl 1.23 (32 s for a week, 130 s for two; a year would take about a
  day). These models are now built without the layer, and a constraint the
  solver does not take natively is refused when it is added instead of being
  reformulated without notice. The AC formulations, and Clarabel, SCS and
  Ipopt, keep the bridges: the conic solvers take only cones. Benders'
  models are unchanged.
- **Master: the initial renewable share is year 0 of the target path.** The
  path to `target_re_penetration` started at the initial share in year 1,
  while the minimum-increment floor and the growth cap counted that share as
  year 0. Year 1's target asked for no growth while the floor asked for
  `min_annual_increment`, and whenever the minimum step bound the path the
  floor stayed one step ahead of it. Year 1 is now one step along the path
  (`initial + (y/Y)·(target − initial)`), in perfect foresight, in myopic
  planning and in the console table. A 25-year run from 15 % to 80 % asks for
  17.6 % in year 1, no longer 15 %.
- **Master: technology build limits hold on the capacity in service.**
  `invest_max_power` and `invest_max_capacity` of technologies, battery
  technologies and electrolyzers capped the sum of every build over the
  horizon, retired or not, so a site whose build retired could not be built
  again. They cap now what is built and still in service in each year, as
  GenX's `Max_Cap_MW` and PyPSA-Eur's `p_nom_max`: a build frees its room
  when it retires. Without a retirement within the horizon nothing changes.
  Myopic planning counts only the builds still in service in the same way.
  Converters, reservoirs, fuel infrastructure and lines do not retire and
  keep a cap on the sum of their builds.

- **Grid Builder: the voltage floor defaults to 30 kV and reports what it
  leaves out.** The floor differs between systems: a level that is
  distribution in one is the grid of another (the 38 kV of an island system,
  the 33 kV of a large country). The default was 66 kV, which removes those.
  It is 30 kV now, in the wizard, in `esfex grid fetch --min-kv` and in
  `esfex.api.grid.fetch`, and the default minimum generator capacity, 0.3 MW
  per kV, follows it (20 MW to 9 MW). The fetch reports, per voltage level
  of the OSM data, the lines, their length and the substations the floor
  keeps and leaves out (`voltage_levels`), and points out a level left out
  that weighs at least a tenth of those kept (`floor_notices`; a line under
  the fetch summary in the wizard). A substation counts at its primary
  voltage: a 110/13.8 kV substation is kept at 110 kV and its 13.8 kV side
  is not modelled.

- **Grid Builder, demand step: the spatial split runs by itself.** After
  the forecast the user had to press *Distribute demand* (about a second)
  and then *Apply*. The split by spatial demand now runs as soon as the
  forecast finishes, so only *Apply* is left. A footprint database, which
  downloads the buildings first, keeps its button and progress bar under
  its options. Buttons of the Grid Builder are one or two words, with the
  detail in their tooltips: *Apply*, *Forecast*, *Add node*, *Add row*,
  *Load CSV…*.

- **Demand forecast: a cell is shared among the nodes whose people live in
  it.** The density model predicts demand per 0.25° cell, about 27 km wide,
  and each cell went whole to the node nearest to its centre. Nodes closer
  together than a cell were left with no demand at all, and the node that
  took the cell carried the demand of its neighbours. Each cell is now cut
  into its 30-arc-second population pixels (GPW v4) and a node takes the
  fraction of the cell's people that fall to it (a cell without a
  population raster is shared by area); the next entry says which node a
  pixel goes to. The system total does not change; the demand of each node
  does, so a forecast run again gives different node files. The bus
  distribution receives the parts of each cell, placed at the centre of
  their population, instead of whole cells.

- **Demand forecast: demand goes to the nearest substation.** PyPSA-Eur and
  PyPSA-Earth give each substation the area nearer to it than to any other,
  and each node the areas of the substations it takes in. The Grid Builder
  places the nodes first, and a population pixel went to the nearest node
  centre, so a node took people that a substation of another node was nearer
  to. A pixel now goes to the nearest delivery point of the network, and a
  node takes what its delivery points take (`split_cells_among_anchors`,
  `demand_anchors`). A delivery point is a delivery bus of a node (its buses
  at the lowest level of its substations). A network reduced to one bus per
  node keeps for each node the positions of the delivery buses it had
  (`GuiNode.delivery_points`, saved as `_gui_layout.delivery_points`; a new
  build replaces them), so the split is by the substations as they stood. A
  node without a bus has no delivery point and takes no demand, and before a
  network exists each node's centre is its delivery point. Between nodes
  this moves 5 % to 11 % of the demand in five island systems (the node of
  one capital goes from 32 % to 38 % of its system's); the system totals do
  not change. In one of them the peak demand that the lines and transformers
  of its buses cannot carry falls from 2.5 % to 0.7 %. Within a node with
  several substations each part of a cell goes to the nearest delivery bus.
  The capacitated transport that split a node's demand by transformer MVA is
  gone, with `allocate_demand_capacitated`: neither PyPSA-Eur nor
  PyPSA-Earth limits a substation's area by its capacity. A project keeps
  its node demand until the forecast is run again.

- **`solver.verbose` decides whether the solver log is printed.** `esfex
  run` overrode it with `logging.console_level`: `basic`, the default,
  turned the log off and `debug` turned it on, so `verbose: true` did
  nothing unless the console level was `verbose`. The console level now
  only sets how many of ESFEX's own messages are shown, as GenX and
  linopy pass the solver's settings through unchanged; `esfex run -v`
  still turns the log on.
- **A fuel route ships what each hour needs.** A route's shipment of a
  period (a day by default) leaves in the hours the destination uses it, up
  to the route's capacity over the period; it used to leave evenly over the
  period's hours. The flat delivery reached nodes without a tank at the same
  rate every hour, so fuel was bought and lost in the hours that did not
  burn it: on one case a dispatch window with primary energy cost 1.0 to 1.3
  % more than with the same fuel needs met freely, now about 0.2 %.

### Removed

- **`MasterProblemAdapter.get_re_targets()`.** The master keys its RE
  targets by (system, year) and the method converted each key with `int()`:
  it raised a `TypeError` on every built master, since the first release,
  and nothing called it. The target each year's dispatch uses is in the
  results file (`master_re_target`), and `esfex.runner.re_target_trajectory`
  gives the master's path.
- **The transfer margin.** `penalties.transfer_margin` (`TransferMargin`)
  priced a slack variable per bus pair and step that the dispatch created
  only for a network without line data, and that no constraint used: it
  was always zero and its penalty changed no result. The variable, the
  penalty, its field in the Studio, the `transfer_margin` series of the
  results (in the results file, a node × node × step dataset of zeros) and
  the `transfer_margin_cost` of the cost breakdown are gone; in the Julia
  API, `PowerSystemInput` has no `transfer_margin_penalty`, and
  `PowerSystemResults` and `CostBreakdown` no field for it. A
  configuration that still sets the penalty loads, with the key reported
  as unknown, and a results file that holds the dataset still opens and
  exports.
- **Grid Builder: GridFinder is no longer a data source.** Its routes are
  predicted from night lights and carry no voltage, and the network is built
  from the lines whose voltage the data states (see Fixed), so the builder
  used none of them. The source is gone from the wizard, from `esfex grid
  fetch --sources` and from `esfex.api.grid.SOURCES`, which are now `osm`,
  `wri` and `gem`; asking for `gridfinder` is an unknown source. A fetch no
  longer queries the GridFinder service (44,870 routes for one country).
- **`dc_power_flow.pwl_loss_segments` and `pwl_loss_segments_master`.**
  The loss segments of the dispatch, the master and Benders are placed by
  `pwl_loss_tolerance_mw` (see Fixed); a configuration that still sets
  either key is read with a warning and the key is ignored.
- **Grid Builder: the opt-in reconnection of islands and the old
  auto-connect.** `build_grid_from_features` and `BuildParams` no longer
  take `reconnect_max_km`: the reconnection it turned on linked islands to
  the network with lines the data does not have, up to that distance, and
  moved the units and demand of the islands left to the nearest kept bus.
  The Studio and `esfex grid build` always passed 0, so the networks they
  build do not change; a script that passes the argument stops with a
  `TypeError` and has to drop it. `iterative_auto_connect` and
  `fuel_auto_route`, which nothing called, go too, with the helpers only
  they used (about 2,300 lines with the reconnection).

### Fixed

- **`esfex.workflows.financial_monte_carlo` and
  `esfex.workflows.otec_capacity_factors` run.** Both ended with a
  TypeError on every call: the first passed `n_simulations=` to
  `run_monte_carlo`, which takes `n_samples=`; the second passed
  `gross_power_kw` to `compute_daily_cf`, which takes the nominal capacity
  factor and the design temperature difference. `otec_capacity_factors`
  now takes `cf_nominal` (default 0.914) and `delta_t_design` (default: the
  median of the series' daily differences), the availability generator's
  values; `gross_power_kw`, which the model never used, is gone.

- **The Studio's solar PV workflow loads with the solarex on PyPI.** Its
  steps imported `CriterionConfig`, `DEFAULT_LULC_SCORES`, `MCDAConfig`,
  `ModuleSpec`, `load_module_database` and `compute_pv_lcoe_sensitivity`
  from solarex's package root, which the released solarex (0.1.1) does not
  export: with solarex installed from PyPI the module of the workflow's
  steps failed with an ImportError (it loaded only with a development copy
  of solarex). ESFEX now imports them from solarex's submodules
  (`solarex.config`, `solarex.data.module_db`,
  `solarex.economics.sensitivity`).
- **The availability profile dialog creates its temporary configuration
  safely.** It named the temporary YAML with `tempfile.mktemp()`, which
  leaves a moment in which another process can create a file under that
  name; it now uses `tempfile.mkstemp()`, and removes the file also when
  the export fails.

- **A first install no longer ends with a segmentation fault.** When
  ESFEX's Julia packages were missing, ESFEX installed them
  (`Pkg.instantiate()`) inside juliacall's Julia, which runs several threads
  (`JULIA_NUM_THREADS`, 4 by default) without Julia's own signal handling.
  Julia's garbage collector stops threads with a deliberate segmentation
  fault, and the install ended the Python process with SIGSEGV, with Julia
  1.12 and 1.13 alike, on a fresh depot as on CI. The install, and the
  opt-in re-resolve, now run in a separate `julia` process, the Julia
  juliacall runs, on the same depots, as juliapkg installs PythonCall.

- **The Dark base map shows a map again.** CARTO's dark tiles now ask for
  an API key and came back as gray squares saying "API KEY REQUIRED". The
  Dark base map now draws Esri's dark gray canvas and its place names,
  from the server the Satellite base map already uses, with no key.

- **Opening a transformer's form no longer swaps its two voltages.** The
  form took each side's voltage from the lines drawn out of and into the
  transformer, the other way round from how the Studio draws them (from
  bus, transformer, to bus), and wrote the to bus's voltage into
  `from_voltage_kv`, which is saved and sets the tap ratio. It now takes
  the voltages of the transformer's own two buses, as loading a project
  does; the lines count only while it still sits on one bus.

- **The transformer and converter forms list each bus on its own side.**
  Their **Connected From** and **Connected To** lists split the lines by
  the way they leave the element, the other way round from how the Studio
  draws them (from bus, element, to bus): a 400/110 kV transformer showed
  its 110 kV bus beside **HV Side (400 kV)**. A line to one of the
  element's two buses is now listed on that bus's side; any other line by
  the way the Studio draws it, into the element on the from side.

- **Changing a transformer's or converter's bus in its form also moves the
  line drawn from that end on the map,** so the single-line diagram, which
  draws a transformer from those lines, shows it on the new bus. Deleting a
  converter now renumbers the lines drawn to the converters after it, as
  deleting a transformer did, and undoing the deletion of a transformer or
  converter brings those lines back as they were.

- **ERA5 (atlite) wind profiles come from ERA5.** The availability
  generator (the Studio's dialog, its command and the Grid Builder's
  availability step) and the advanced wind wizard passed the source name
  `era5_atlite` to windrex, which knows ERA5 through atlite as `era5` and
  takes any other name for Open-Meteo: with that source, solar profiles
  came from ERA5 and wind profiles, silently, from Open-Meteo. Each package
  now gets the name it knows, and an unknown source name is an error
  instead of Open-Meteo.

- **A perfect-foresight master's binding report puts the rows of its
  representative days in their year.** The master builds a day's power
  balance, line limits, units, ramps, batteries and reserves with the
  dispatch's functions, which named them without a year or a day
  (`balance_b3_t5`): the report put them in the group `all` (58 % of the
  rows of a 2-year master), and every name came back once per day. On a
  master day those functions now end each name in the day's `_y{y}_d{d}`,
  as the master's own day rows (`balance_b3_t5_y2_d4`); only the build
  limits over the whole horizon stay in `all`, and no name repeats. The
  dispatch's names do not change.

- **The test process no longer crashes when it ends, and CI lets it end
  normally.** Forms built without a parent outlived their tests, kept
  alive by their model's signals, and PySide deleted them only when Python
  shut down; with PySide6 6.12 that deletion crashed the process after the
  test summary (exit code 139 on every CI runner since November, with
  every test passed), and CI ended the process early to get past it.
  `tests/conftest.py` now deletes the widgets a test opens after the test,
  and the remaining ones at the end of the session (testing guide, "Pytest
  Fixtures"). The Studio closes cleanly: its forms belong to its window.

- **Every row of the master and the dispatch has a name, so the master's
  binding report says which kind of row binds.** The power balance, the
  line capacities, the line losses, the limits of the existing generators,
  batteries and converters, their ramps, the curtailment definition, the
  cost-curve segments, the master's start-up relaxation and the TSAM
  intra-period ranges were built without a name, and the report put them
  all in one family `unnamed` (in a master of a 136-bus system, about six
  rows in ten). They are now named after the constraint catalogue
  (`balance_b{b}_t{t}`, `kcl_b{b}_t{t}`, `line_cap_pos_l{l}_t{t}`,
  `gen_max_g{g}_b{b}_t{t}`, …) and reported as their families
  (`power_balance`, `line_capacity`, `gen_capacity`, `battery_power`, …);
  an LP file shows the names. The names cost about 2 µs per row when the
  model is built; the solve is unchanged.

- **The Studio's availability dialog generates the profiles it lists.**
  It listed one row per node of a generator (`wind_n0`, `wind_n1`, ...)
  and asked the generator for those names, which no generator of the
  configuration has, so *Generate* wrote no profile. It lists one row per
  generator, with its nodes.

- **A bus whose generator is its only use is saved as `connection`, not
  `mixed`.** On every save the Studio set the role of each bus it had not
  been told about, and called every bus with a generator or battery
  `mixed`, even without demand: a plant bus set to `connection` by a script
  came back `mixed`, and the demand distribution offers `mixed` buses the
  node's demand. A `connection` bus connects generators, batteries,
  transformers or lines and takes no demand; a `mixed` bus has generation
  and demand. Such a bus is now `mixed` only when it takes demand. The
  models do not change: they read the role only with `demand_fraction`.

- **A window on a whole unit is saved once, not once per node.** The
  interruptions calendar shows one row per unit and node, so loading a
  project spread a window on a whole generator or battery over every row
  of the unit, and saving wrote one window per node: a project of 62
  windows held 692 after one save. For a battery it also changed the
  result: a battery window cuts the whole battery and overlapping windows
  multiply, so a 50 % derate of a battery at three nodes became 12.5 %.
  The same window on every node of a unit, or on several nodes of a
  battery, is now written once, without a node.

- **Docs: a unit that leaves for good is retired, not given an outage
  window to the end.** A window gives the unit back when it ends, so one
  drawn to the end of its year or of the 25-year calendar returns the unit
  in a longer run. The scheduled-interruptions and configuration guides now
  say how to retire it by its `life_time` (as PyPSA's `lifetime`), with a
  window for the rest of the year it leaves; a window alone also kept its
  fixed O&M.

- **The Studio reads and saves each node's transmission investment.**
  `nodes.transference_invest_cost` and `transference_invest_max` hold one
  value per node, but the Studio read them as the diagonal of a node
  matrix, so every node but the first showed 0, and it never wrote them:
  a saved project kept the values of its file whatever the node form said,
  and a project built in the Studio had no transmission investment. The
  node form is now their only editor and saving writes them from the
  nodes; the Investment Portfolio no longer offers a Transmission type,
  whose entries were never saved.

- **The master leaves out a converter with both ends in one node.**
  The master has one bus per node, so the converter between the AC and the
  DC bus of an HVDC terminal had both ends on that bus, and the node's
  balance counted only its AC side: its inverter injected power that no
  rectifier had taken, and the master served load with it for free (on a
  three-node network with an HVDC link it built no solar and no storage).
  Such a converter is now
  left out of the master, as the lines and transformers inside a node are
  and as PyPSA's clustering drops a link whose buses fall in one cluster;
  the dispatch keeps it, and what the master builds on a converter between
  two nodes reaches the same converter in the dispatch. A converter's master
  ends are the nodes of its buses.

- **The Studio keeps a system's `dc_power_flow.loss_model` on save.**
  The Studio writes the angle limit and the slack bus it edits, and wrote
  only those two, so a project saved by the Studio went back to the
  default loss model; the settings it does not edit are now kept.

- **Each system of a multi-system run keeps its own RE target and yearly
  increments.** A merged run gave every system the lowest
  `target_re_penetration` of all systems, the lowest
  `min_annual_increment` and the highest `max_annual_increment`: a
  system with a 100 % target run beside one with 50 % was asked 50 %, and
  a system's own floor and cap on the yearly growth were lost. Each
  system now goes to its own target within its own increments, in the
  master (perfect foresight, myopic, stochastic and Benders) and in the
  dispatch, as GenX's energy share requirement holds per zone and as the
  CO2 budget already is per system. The results file keeps each
  system's target beside their mean (`master_re_target_systems`,
  `master_re_target_by_system`), the results API returns it as
  `re.target_by_system`, and the master's summary table has a target
  column per system. Single-system runs are unchanged. Julia:
  `SystemNodeRange` carries the system's `target_re`,
  `min_re_increment` and `max_re_increment` (NaN: the input's).

- **The Studio's sensitivity dialog takes only the master's LP file.** It
  took the first `.lp` file of the run's `logs/` folder by name: a failed
  Benders model (`benders_*.lp`) before the master's
  `master_problem_debug.lp`, or a dispatch window that is not optimal
  (`window_infeasible_*.lp`) when the master's file was missing, and the LP
  mode then perturbed that model. It now takes only
  `logs/master_problem_debug.lp`; without it the label says that a run
  writes it with `ESFEX_MASTER_DEBUG_LP=1`, where it said "(auto-detected)"
  with no file taken. **Browse** still picks any file.

- **Two AC areas joined by a DC line are two synchronous areas for the
  investment zones.** The areas follow PyPSA's rule (AC lines and
  transformers join nodes, DC lines and converters do not), but a positive
  entry of the node adjacency matrix joined two nodes too, and the matrix
  holds the MW of every line, DC ones included (the Studio saves it so, and
  the node-level model transfers through it). Two areas joined by an HVDC
  line came out as one, so an automatic zone could lie on both sides of the
  link, and the Studio offered and accepted such a zone. A pair of nodes
  joined by a line or transformer now takes its area from them; the matrix
  joins only the pairs no branch joins (a case given by its nodes alone, or
  a development zone's node). The matrix does not change, and links
  between systems, which the model treats as AC lines, still join.
- **With development zones, the master takes the reservoir inflows of a
  multi-system run from the run's profiles, each system's at its own
  nodes.** The zone nodes widened the run's availability profiles but not
  its inflow profiles. The master takes a unit's profile from the run only
  when it has a column per node, so it read the inflow files again, each as
  if it covered the merged nodes: a reservoir of the second system got
  that system's last column at all of its nodes (two systems with inflows
  [5, 6] and [7, 8] and one zone: [8, 8] instead of [7, 8]). The inflows
  now get the zone columns too, as the availabilities do (a zone node has
  no reservoir, so nothing reads them). The dispatch was right, and a
  single-system run gave the same plan either way.
- **The LP mode of the sensitivity analysis solves the master's model,
  read by HiGHS.** The module read the LP file with a reader of its own,
  which took the exponent of a number such as `1.38e-5` for a coefficient
  of its own (-5): on the file of a three-year test master 159 of the 690
  costs were wrong, and the model solved was another one (cost -58,224
  against the master's 0.2933). The load-shedding group and KPI looked
  for `op_ll_*`, a name the master does not give (`op_y1_d1_ll[1,1]`), so
  both were always empty; the tests wrote their files with those names.
  HiGHS now reads and solves the file through `highspy`, a dependency
  declared from now on (`esfex.sensitivity.lp_model` takes the place of
  `lp_parser`); the groups follow the master's names, and a test reads the
  file a master writes. Three right-hand-side groups are gone:
  `re_target` and `curtailment_limit`, whose rows have a zero right-hand
  side (the share is a coefficient of the row), and `demand`, which
  matched no row. The investment and CO2 budgets stay. The `curtailment`
  KPI is gone from the LP mode, and the Studio's dialog disables it there:
  it added up `curtailment_excess_*`, the excess over the limit, as the
  master has no curtailment variable. A KPI or a parameter the file cannot
  give is an error instead of a row of zeros, and a solve has no time
  limit (it had 300 s).
- **Fuel no longer leaves a tank for nothing.** The fuel drawn from a tank
  had to cover the fuel used, and a unit's output was at most what its fuel
  gives: two inequalities, so fuel could be drawn, or burnt, without being
  used. It paid wherever getting rid of fuel was worth something: an
  electrolyzer ran on surplus power to spare its curtailment and its
  hydrogen was drawn from the tank into nothing (31 t in a one-day test
  with nobody using hydrogen), and a shipment that reached a full tank was
  reported as burnt. Both rows are equalities now (`hr_demand_coverage_*`,
  `pe_coupling_gen*`, `pe_coupling_tech*`), in the dispatch and in the
  master's days, as in PyPSA, where every balance is an equality. The one
  amount a model does not choose is the fuel shipped in an earlier dispatch
  window and still in transit: what the tank cannot take of it overflows
  through a variable that exists only where such a shipment arrives,
  bounded by it and unpriced (`hr_arrival_overflow_*`), and the results
  file says how much (`primary_energy/total_arrival_overflow/{fuel}`).
  Results change for systems with electrolyzers whose hydrogen had no use,
  which made hydrogen to avoid curtailment: they now curtail. A model
  without that keeps its size and its optimum.

- **A corridor that cannot be expanded has no investment variables in the
  master.** Every pair of buses joined by a line got an investment
  variable per direction and period, also without room to invest: at
  `transference_invest_max` of 0, with the room used up by earlier years
  of a myopic run, or with room at one end only (the two directions are
  held equal, so the smaller one binds). Those variables were fixed at 0,
  each with a capacity state, its definition row, a symmetry row and a
  cumulative limit. They exist now only where they can be non-zero
  (`corridor_invest_room`). No result changes. On a 136-bus system without
  transmission investment this removes 0.4 % of the master's variables and
  0.3 % of its rows.

- **The log says once that an RE target shortfall is priced at the
  default.** `penalties.fre_penetration_loss` of 0 or less means
  100 $/MWh, in the master and in the dispatch. The dispatch warned
  "fre_penetration_penalty not configured" every time it built a window,
  hundreds of lines per year, for a value the configuration does give.
  A development run with an RE target now says it once, at its start, with
  the value configured and the price used. The price is one rule in Julia
  for the master and the dispatch (`re_shortfall_penalty`). No result
  changes.

- **The fuel block has no emission variables.** The dispatch's fuel model,
  which the master also runs on its representative days, had a variable and
  a row per fuel, node and step for the CO2 of the non-electric fuel use,
  and another per node and step for their sum. Nothing read them: not the
  cost, not the CO2 budget, not the results. Where no sector burns the
  fuel, the row held the variable at zero. They are gone, as the power
  plants' CO2 already is an expression. No result changes; a fuel model
  with two fuels has about a fifth fewer variables and rows. The CO2 the
  model prices, limits and reports is the power plants', as before.

- **A run holds each sector's share of the demand, not a series per
  sector.** With `sector_distribution` and `electric_demand`, the run held
  each sector's demand as hours × nodes over the whole horizon, made by a
  Python loop over every hour and node: on a 136-node system over 26 years
  with 4 sectors, about 1 GB for the whole run and 31 s to build. The
  shares are fixed in time, so each window now takes its sectors' demand
  from its own net demand times the shares, and so does the reservoirs'
  mid-term schedule: the same values, as the shares commute with the
  averaging to the time step and with the rooftop scaling. The nodes of
  development zones get sector columns too (with no demand), which the
  run's series lacked. `create_sectoral_demand` multiplies by the shares
  (`sector_shares`) instead of looping.

- **A run holds the demand once.** The base demand, the EV demand and their
  total were three arrays of hours × nodes over the whole horizon, kept for
  the whole run. Without EVs the EV demand is zero and the total is the
  base demand, so one array of content was held three times; with
  development zones the three were copied again with the zone nodes'
  columns. The total is now the base demand's own array when there is no EV
  demand to add, an EV demand of zero is held as one value, and the zone
  nodes keep both. With EVs, the demand the master plans with (base + EV)
  is released when the master ends. On a 136-bus system over 26 years the
  demand held falls to a third. A plugin's `post_demand_loaded` receives
  the run's own arrays, as before: it returns a new array instead of
  writing into them.

- **The dispatch of a multi-system run asks each system its own RE
  target.** The master has an RE target per system, each on its own path
  from its own starting share. The dispatch had one target for the whole
  network, the first system's: the other systems' targets were not asked of
  it, and the first system's could be met with any system's renewables.
  The dispatch now has one target row per system, over that system's
  generation, with that system's value on its path, capped at what its own
  renewables can deliver for its own demand, and its own shortfall. The
  rows are named `re_penetration_target[{system}]`; a single system keeps
  `re_penetration_target`. `master_re_target` of a year, one number, is
  the systems' targets weighted by their demand. A single-system run is
  not affected.

- **Capacity adequacy counts a transformer between two nodes.** The
  import limit of the master's adequacy rows was read from the adjacency
  matrix, which holds the lines only, while the plan's days carry power
  through lines and transformers. A node fed through a transformer from
  another node paid the adequacy shortfall for load its days served in
  full, or the plan built transfer capacity on a transformer with room to
  spare. The limit is now the capacity of every branch between the two
  nodes, the same network the days use. A network whose transformers all
  join buses of one node, the usual case, plans as before.

- **The constraint catalog and the master's diagnostic families listed rows
  that no longer exist.** `reserve_dynamic_zero_*` (also a family prefix of
  the binding-constraint report), `res_no_pump_*`, `res_no_spill_*`,
  `res_zero_*` and `co2_emissions_def_*` are gone from both: the variables
  they fixed at zero are not created where they would be zero, and the
  emissions per node are an expression. The catalog's family table now
  lists the `cumul_trans*` rows of the transmission build limit, which the
  report already grouped under it.

- **A unit profile with one column is held once.** An availability or
  inflow file with a single column holds wherever the unit stands. The
  reader copied that column to every node, so a run kept hours × nodes
  values per unit for hours values of content, for as long as it lasted,
  and each profile went again, in full, into the Julia structs of the
  master and of every dispatch window. A generator without a profile, or
  without inflow, got a full matrix of ones or of zeros there. The cost
  grows with units × nodes: it is largest where every unit stands at one
  node of a large network. A single column is now one column on both
  sides. In Python the profile is a read-only view that repeats the column
  along the nodes (`esfex.utils.profiles`) and reads as `[hours × nodes]`.
  In Julia it is a `UnitProfile`, a matrix type that answers the column for
  any bus, so the model reads `availability[t, b]` as before. A file with a
  column per node is held as given. This is how PyPSA and GenX hold a
  generator's series: one column per generator. Results do not change. On
  a 136-bus system with 36 one-column profiles, seven of them 26 years
  long, the profiles take 1/136 of what they took and the memory in use
  when the master starts fell by 73 %. Two things change for code that
  uses these values directly. The fields `availability` and
  `reservoir_inflow` of `GeneratorConfig`, `BatteryConfig`,
  `TechnologyConfig` and `BatteryTechnologyConfig` are `UnitProfile`s: a
  matrix passed to their constructors converts, and `Matrix{Float64}(profile)`
  gives a matrix to modify. And the array that `load_availability_profile`
  and `load_inflow_profile` return for a one-column file is read-only:
  `np.array(profile)` gives a copy to modify.
- **With two or more development zones, every zone node gets its
  availability.** A unit's profile takes, for each zone node, the column
  of the zone's reference node. The columns were added one zone at a time
  and each pass skipped the profiles the pass before had widened, so with
  two or more zones every profile got one more column, for the first zone,
  and was narrower than the node set. In the dispatch a unit at a later
  zone's node then had no availability column: it ran at full availability
  where nodes are mapped to buses, and the model failed with an index
  error otherwise. The master read the file again instead, which gave a
  one-column profile its values and gave the zone nodes of a profile with
  a column per node the last node's column.
- **The Grid Builder's hydro profiles follow the plant's river.** Every
  hydro unit got one curve drawn from its latitude: north of 10° N it peaked
  in late May and bottomed in November, in the Alps as in tropical islands
  whose wet season runs from May to October, and within 10° of the equator
  it peaked around August on both sides of it. With weather data the profile
  now takes the daily river discharge of the plant's cell in the weather
  year: the GloFAS reanalysis through Open-Meteo's Flood API (no key), the
  0.05° cell nearest to the plant, as atlite reads GloFAS. Each day's flow
  is held over its hours, and the profile is scaled so that the year keeps
  the annual factor of 0.45 with the output capped at rated power. Against
  two years of official monthly energy of a fleet of 21 hydro plants, the
  correlation of the fleet's monthly shape rose from 0.38 to 0.80. A plant
  whose cell has no discharge in the weather year (a dry cell in an arid
  basin, or a year before 1997, where the service has no data) gets no
  profile and is named in the build report, like a wind or solar unit
  without weather data. Without weather data (`--no-weather`) hydro gets its
  flat annual factor, as wind and solar do: no season is drawn without data.
  `compute_hydro_cf` is gone.

- **Charge and discharge of a battery share its converter.** The dispatch's
  "mutual exclusivity" of charge and discharge was a status variable in
  [0, 1] with twice the battery's power as its big-M: at 0.5 it allowed both
  flows in full, so it restricted nothing, and the master's days had no such
  limit at all. Where a surplus is curtailed at a cost the nodal price is
  negative, and a battery whose round-trip losses dispose of energy for less
  than the curtailment cost then ran both flows at full power in the same
  step, which no converter does. Batteries (dispatch and master), the
  battery technologies' days and the EV fleet (charging and V2G) now have
  one limit for both flows, `charge / P_ch + discharge / P_dis <= 1`: the
  tightest linear form of "charge or discharge", and GenX's rule for storage
  with symmetric charge and discharge. Both flows in one step remain
  possible within it (a unit alternating within the step, or some units of a
  group charging while others discharge) and are still chosen where the
  price is negative; a battery whose cost per MWh lost is above the
  curtailment cost never does. On a 136-bus system with batteries at every
  bus, 15 % of the energy a year's dispatch discharged came out in steps
  where the same battery was charging; with the limit it is 9 %, with 7 %
  less battery throughput, 1 % more curtailment and the same cost within
  5 parts per million. The master's objective moves by 2 parts per million
  and its plan does not change. The status variables (`bat_cs`,
  `ev_charge_status`) and their rows are gone, which takes 6 % of the
  columns off each window: the windows solve about 15 % faster and the
  mid-term schedule over 40 % faster. The master's battery-technology rows `bt_dis_cap_*`
  and `bt_ch_cap_*` are one row, `bt_pow_cap_*`.

- **Negative nodal prices and voltage angles reach the results.** A node's
  price and voltage angle are the largest among its buses, and that maximum
  started at zero: a negative price (a node whose surplus is curtailed at a
  cost) and a negative angle were written as zero, in the results file and
  in everything computed from the prices (system price, congestion
  component, selling prices, capture rates). The first bus now sets the
  node's value.

- **A rolling window counts its share of an RE target's shortfall.** The
  dispatch's RE target is one constraint over the window, and its slack was
  a variable per node and step. Nothing told those variables apart, so the
  solver left the whole shortfall of the window in one step, and a window
  with an overlap counted all of the shortfall's cost when it kept that
  step and none when it did not: the `fre_penetration_cost` of a year whose
  dispatch missed its target depended on where the solver left the slack.
  The slack is one variable now, the MWh the window is short
  (`re_target_shortfall`), as the master's annual shortfall and the CO2
  budget's violation, and the steps a window keeps carry `keep / hours` of
  its cost. The window's optimum does not change.
- **A master that HiGHS's interior point leaves undecided is solved by the
  simplex.** A HiGHS monolithic master whose configuration sets no LP
  method runs interior point without crossover. On small masters whose
  costs span many orders of magnitude that method stops with `no progress`
  and an unknown model status, and the run ended there (`MasterProblem
  solver failed: status=OTHER_ERROR`) with advice to set `solver_method:
  simplex`; 3 of the 249 master solves of ESFEX's Julia tests end that way
  under this method, and the solve with IPX alone that follows every
  `OTHER_ERROR` of a HiGHS master decides two of them. ESFEX chose the
  method, so its failure no longer ends the run: a master still undecided
  after IPX is solved again from a cold start with HiGHS's simplex, with a
  warning in the log (the third of those masters: optimal). It is the
  rule of HiGHS's own solver selection, where the simplex follows an
  interior point that HiGHS picked and that ended in an error, with an
  unknown status or without telling unbounded from infeasible
  (`OTHER_ERROR`, `NUMERICAL_ERROR`, `INFEASIBLE_OR_UNBOUNDED`).
  A master that ends optimal, infeasible, unbounded or at a limit is not
  solved again, and a method written in the configuration is not followed
  by another. On a large master the simplex can take far longer than the
  interior point did, within `solver.time_limit`. MGA, the NPV re-solves
  and the stochastic master solve the same way: the fallback travels with
  the master's input (`MasterProblemInput.method_fallback`,
  `optimize_falling_back!`).

- **The solved master no longer stays alive during the dispatch.** To
  call JuMP on a model by name, the bridge bound it to a global of Julia's
  `Main` (`_mp_model`, `_ps_model`), and a global keeps its model alive
  with its solver's memory after the adapter is gone. In a `development`
  run the solved master stayed through the whole dispatch that follows:
  nine tenths of Julia's heap after a 6-year master of a 136-bus system.
  The bridge now passes every model to Julia as an argument and leaves none
  in `Main`, and Julia collects the master during the first dispatch
  windows. The process hands that memory back to the system only in part
  (a sixth of its memory in that run): the rest stays free inside the C
  allocator, which reuses it.

- **In perfect foresight the dispatch gets the year's RE target, not the
  share the master's plan reached.** Each year's dispatch was handed the RE
  share the master's plan reached on its representative days as its
  target, where the myopic mode and the documentation give the master's
  path (`target_re_penetration` over the horizon, the steps clamped to the
  increments). The dispatch then had a target even with
  `target_re_penetration: 0`, lost the configured one when the plan fell
  short of it, and was held to the plan's own outcome when the plan passed
  it: every dispatch window below the share the representative days
  reached paid `FRE_penetration_loss` per MWh. Both planning modes now hand
  on the same path; without a target the dispatch has no RE constraint.
  The `master_re_target` of the results file follows.

- **The master charges the curtailment of candidate renewables with or
  without a curtailment limit.** `curtailment_cost` on the curtailment of
  the variable renewable technologies the master builds (capacity in
  service × availability − output) was added only when
  `max_curtailment_ratio` was below 1. With the limit switched off
  (`max_curtailment_ratio: 1.0`) the master curtailed its candidates for
  free, while the existing renewables and the dispatch paid
  `curtailment_cost`: it built more variable renewables and less storage
  than the dispatch then valued. The cost no longer depends on the limit
  (Benders' subproblems and cuts follow the same rule). Runs with a limit
  (the default, 0.05) do not change. On a three-year test of a 136-bus
  system with the limit off, the master now builds 22 % less wind and
  five times the battery power.

- **Reservoirs in rolling windows follow the year's mid-term schedule.**
  Each window kept its reservoirs cyclic: the level at the end of the
  window within `soc_end_tolerance` of the level at its start. The band
  applied at the end of the look-ahead while the next window starts at
  the last kept step, so the level drifted from window to window; it was
  relative, so a reservoir that started a window empty ended it empty;
  and no window kept water for a dry season it could not see. In a
  two-node test with a wet and a dry season (48 h windows) the reservoir
  was empty by May and never refilled, and the year burned 28.9 GWh of
  diesel that the year solved at once does not need. Before the windows
  of a year the dispatch now solves the year once as a linear program
  on daily steps (no unit commitment, N-1 security, fuel supply chain
  or annual operating budget; reservoirs cyclic over the year), as
  Dispa-SET's mid-term scheduling does, and each window ends at or above the level of that schedule at
  its last hour, look-ahead included (`res_end_target_*`). The level is
  a soft minimum: the shortfall is priced as the batteries' year-end
  floor (10 % of the load-shedding price per MWh) and reported in
  `soc_violation_cost`. In the test the windows now turbine the
  278.7 GWh the year solved at once does, the diesel falls to 1.5 GWh
  and the year costs 0.27 % more than solved at once (1.5 % before,
  with the reservoir left empty at the end of the year). The mid-term
  run sees daily averages by default, so a peak within a day is not in
  its schedule (`temporal.mid_term_resolution_hours` sets another
  step). A year solved as one window, the master's days and Benders'
  subproblems keep the cyclic band; so do the windows, with a warning,
  when the mid-term run does not solve.
- **Reservoir water balance on steps other than 1 h.** The level is an
  energy (MWh-eq) and the inflow, turbined output, pumping and spillage
  are rates (MW-eq), but the balance added the rates to the level with
  no step length; the evaporation rate per hour was applied once per
  step and `cascade_delay_hours` was counted in steps. On steps of 24 h
  a reservoir received and gave one hour of water per day: in the
  two-node test the year on daily steps turbined 330.5 GWh where the
  water allows 278.7 GWh. A step now moves the level by the flows times
  its hours and keeps `(1 - rate)^hours` of it, and the cascade delay is
  rounded to whole steps. The master's representative days and Benders'
  subproblems use the same balance (`temporal.resolution_hours` above
  1), and the master's seasonal linking takes a period's evaporation
  over its hours. Hourly runs are unchanged.
- **Master: buses joined by transformers alone are a network.** The
  master and Benders' subproblems built their DC network only when the
  network had line data; the dispatch builds it for every network of
  more than one bus. In a system whose only branches are transformers
  each bus was an island in the plan. With a unit at one bus, 80 MW of
  demand at the other and a 10 MVA transformer between them, the master
  shed all the demand (700,800 MWh a year) and built nothing, while the
  dispatch passed 10 MW through the transformer. The master now uses
  the dispatch's rule (`has_dc_network`): it serves 10 MW through the
  transformer and builds the 70 MW it lacks when the node allows
  transmission investment. The links of the adjacency matrix of a
  network with no line data are part of the master's network too, as
  in the dispatch.
- **Transmission built on a transformer reaches the dispatch.** Every bus
  takes its node's `transference_invest_max`, so the master offers
  transmission investment on two buses joined by a transformer and no
  line, charges it at the node's `transference_invest_cost` and counts
  what it builds on the transformer's limit. The runner handed the
  builds to lines only. With a 10 MVA transformer ahead of 80 MW of
  demand the master built 70 MW and the dispatch, its transformer still
  at 10 MVA, shed 70 MW in every step. The MW built on a pair of buses
  with no line now raise the `rated_power_mva` of its transformers, in
  proportion to their rating, in the dispatch and in the later masters
  of a myopic run.
- **Master: a corridor's build is split among its parallel lines.** The
  MW built on a corridor (a pair of buses) were added whole to each line
  between the two buses. With two parallel 5 MW lines to 50 MW of load
  the master built and paid for 20 MW and each line gained 20 MW, where
  one 10 MW line pays for 40 MW. The dispatch and the later masters of a
  myopic run already received the build once, split among the lines in
  proportion to their capacity (equally when they have none), so they
  had half the capacity the master had planned with. The master and
  Benders' subproblems now split it the same way; a transformer beside
  a line receives nothing, as in the dispatch.
- **Master: a candidate corridor is a link until it is built.** A corridor
  of 0 MW that the master can build was in the DC flow with its reactance,
  built or not. Unbuilt, it carried nothing, and where it closed a cycle
  with existing lines it held the flows of the path between its two ends to
  a zero sum, as a line that is there with no capacity: with two 100 MW
  lines from a cheap unit to the load and a candidate between their far
  ends, the dear unit served the load, and where the candidate was cheap
  the master built 33 MW of it that nothing needed. A candidate corridor
  now carries what is built on it and is outside Kirchhoff's voltage law,
  as PyPSA-Eur prescribes for candidate lines and as the hybrid model of
  transmission expansion does (Villasana, Garver and Salon 1985). Once
  built it is a line with its reactance in the dispatch and in the later
  masters of a myopic run. A line that exists and that investment
  reinforces stays in the law. Benders' subproblems follow the same rule.
- **A branch out of service no longer blocks the paths parallel to it.** A
  line or transformer on a scheduled outage at availability 0 kept its
  flow–angle row, which at zero flow held its two ends at the same voltage
  angle, as if the open branch were a short circuit for the angles. Of two
  circuits between the same buses with one out for maintenance, the other
  carried nothing, and the load behind them was shed. A branch out of
  service now leaves the cycles of Kirchhoff's voltage law in those steps
  (see Changed), and the angles are computed over the branches in service.
- **ACOPF: `voltage_angle` holds the AC model's angles.** In the ACOPF modes
  the result held the DC model's angle variable, which no constraint of the
  AC model used. It now holds the angles of the polar and rectangular
  formulations; the relaxations in W-space (SOC, QC, SDP) do not determine
  them and give 0.
- **N-1 duals are written in USD/MW.** The HDF5 file labels the generation
  and transmission N-1 reserve duals USD/MW, but they were copied from the
  model in M$/MW, a million times too small. With the models in $ (see
  Changed) they are in USD/MW.
- **Master: batteries keep their minimum state of charge.** The dispatch
  holds a battery's state of charge at or above `1 − max_DoD` of its
  energy; the master let it run down to zero, for existing batteries, for
  battery technologies and in the TSAM inter-day state. With `max_DoD` 0.9
  the master counted 11 % more usable energy than the dispatch could use,
  so it could plan too little storage. The master now keeps the same bounds
  as the dispatch, and its starting state of charge within them.
- **Master: a corridor gains at most `transference_invest_max` over the
  horizon.** The limit bounded each year's build, not their sum, so a
  perfect-foresight master could add the limit in every year. The sum is
  capped now (`cumul_trans_*`, reported with the other build limits).
- **Myopic planning: later years see the lines earlier years built.** The
  lines a myopic year built were added to the network only for the
  dispatch. Every later year's master started from the original lines, so
  it could build, and pay for, the same corridor again, and the dispatch
  then added both builds. The builds are existing capacity in the later
  masters now, which may add only what is left of the corridor's limit.

- **Grid Builder: a line tagged with several voltages is a line at each.**
  An OSM way that carries circuits of two voltages on shared towers is
  tagged with both, `voltage=230000;115000`. The builder read one line at
  the highest voltage, with the first `circuits` value, so the circuits of
  the other voltage were missing from the network. Such a way is now one
  line per voltage, as PyPSA-Eur's OSM cleaning splits it: a `circuits` or
  `cables` tag with one value per voltage gives each line its own, a single
  value is shared out evenly (at least one circuit each), and a `frequency`,
  `capacity` or `rating` tag with one value per voltage goes with its
  voltage. Two values of the same voltage and frequency are one line with
  both circuit counts. The build report counts the ways split. On the 23
  such ways of one island system, before simplification, 230 kV loses 19
  circuit-km and 115 kV gains 25: 230 kV is at 110 % of the published length
  instead of 113 %, 115 kV at 83 % instead of 81 %. The two such ways of
  another change it by less than 10 circuit-km; three more systems have
  none.

- **Grid Builder: a bus keeps the frequency the data states.** The builder
  took frequencies from a 50/60 Hz map and then gave each AC-connected area
  its majority frequency. The 50 Hz and the 60 Hz part of one country,
  joined by a few branches whose tags disagree, became one area: 1,564 buses
  ended at 50 Hz and 66 at 60 Hz, the 60 Hz part included. The frequency the
  data states (the OSM `frequency` tag, `frequency_hz` of other sources) is
  now part of a bus's identity, as direct current is. Station clustering,
  line merging, line splitting at substations and the reduction to the node
  mesh never join buses of different stated frequencies. A bus without one
  takes the frequency of the nearest stated bus in its network, and the map
  only fills areas where nothing is stated. A station that states two
  frequencies gets buses at each. That country now has 823 buses at 50 Hz
  and 832 at 60 Hz, and one of its islands is an area of its own; five
  island systems do not change. The report names the lines and transformers
  that join two stated frequencies (8 in that country: a tag is wrong or a
  converter is missing) and the stations with two frequencies (6 there).
  These stations have no frequency converter yet; converters and their
  ratings come with the infrastructure database.

- **Grid Builder: a line belongs to the domain when both of its ends lie in
  it.** The Geofabrik reader kept a line by the mean of its vertices, which
  for a sea crossing falls in the water, and the clip that follows kept any
  line with one vertex inside, a line that leaves the domain included. A
  line is now kept whole when both of its ends lie in the domain, widened by
  0.02° so that an end at the shore is inside, and left out otherwise: the
  rule of PyPSA-Earth. One country gains 530 lines the reader had dropped
  (950 km of route): a 172 km line at 275 kV and a 164 km line at 187 kV
  along a coast, a 250 kV direct-current link between two islands (155 km in
  four ways, cables and a 97 km overhead section) and the 46 km cable of a
  500 kV link across a channel; it loses one 66 kV line of 18 km that ends 3
  km outside the domain polygon. An island system gets the 38 kV submarine
  cables from its main island to two smaller ones (35 km): the network is
  one electrical island instead of two and the nodes without a bus go from 7
  to 5 (9.6 % to 5.3 % of the peak). Another gains 36 short lines near the
  coast (18 km) and a third 13 (7 km); two more do not change, and none of
  the five loses a line. The domain has no sea area of its own: a line that
  ends at sea, more than 2 km from the polygon, is left out.

- **Grid Builder: the network is built from the lines whose voltage the data
  states.** An OSM way without a `voltage` tag and a route GridFinder
  predicts from night lights have no voltage. The builder inferred one.
  Lines that took the voltage of the substation at their end, which voltage
  propagation carried along the predicted feeders, doubled the transmission
  levels of three island systems against their published length (circuit-km,
  the 110 kV of the first: 10,323 against 4,560; the 138 kV of the second:
  5,877 against 3,230; the 138 kV of the third: 830 against 382). Given the
  medium voltage instead, they made a network that does not exist: 9,950
  circuit-km at 33 kV in the first, 4,740 at 34.5 kV in the second, 2,160 at
  33 kV in the third, nearly all of it GridFinder. Reduced to one bus per
  node and level, its short segments became low-impedance ties in parallel
  with the transmission grid; 22 of the 24 lines that saturated in the
  dispatch of three systems were GridFinder's, and the solver burnt energy
  in them. These lines are now left out of the network, as PyPSA-Eur and
  PyPSA-Earth leave them, and the build report gives their count and length.
  The transmission levels are those of the tagged lines again (circuit-km,
  with the fix below: 3,974, 3,053 and 385 at those three levels). Buses of
  five systems: 256 to 124, 157 to 63, 54 to 21, 204 to 129 and 36 to 10. A
  node whose only lines had no voltage is left without a bus (28 nodes with
  9.6 % of the peak in one system, 22 with 48 % in another): where OSM maps
  no transmission the model has none, and the gap is one of data. An island
  whose lines carry no voltage tag keeps its substations and plants and has
  no lines.

- **Grid Builder: merging the segments of a line adds no circuits.** OSM
  maps a line as many short ways, which the builder joins into whole lines.
  The joined line took the highest circuit count of its segments, so a
  double-circuit stretch made the whole chain double-circuit: the circuit
  length of the built network exceeded that of its own data by 19 %, 15 %,
  11 % and 28 % in four systems (the 500 kV of one at 121 % of the published
  length with the data at 104 %; the 220 kV of another at 122 % with the
  data at 104 %). Two segments now join only where exactly two lines of that
  voltage meet and both carry the same number of circuits, the condition
  PyPSA-Eur applies; where the count changes the point stays a bus and each
  line keeps the circuits its tags give it. The built circuit length is that
  of the data again. Levels the excess had made look complete show their
  real coverage (a 115 kV level at 56 % of the published length, a 66-77 kV
  one at 55 %).

- **Grid Builder: a node's demand is delivered at its substation.** The
  demand split gave a node's demand to its lowest-voltage buses, and a
  distribution line that ends in the node away from its substation leaves a
  bus at the bottom voltage: one node had its 127 MW peak on a 13.2 kV bus
  fed by two 9 MW lines, beside its 38 kV bus behind a 900 MVA 115/38 kV
  transformer. Demand now goes to the lowest level of the node's substations
  (its buses that end a transformer), and to the lowest-voltage buses only
  in a node without one. In that system the peak demand its buses' lines and
  transformers cannot carry falls from 9.6 % to 3.7 %, and in the first 48 h
  of a unit commitment the load shed from 13.6 % to 4.8 %; the lines no
  longer lose energy the shed demand would have used (losses 6.3 % to 2.2 %
  of supply), and their loss repair settles in one round where it ran into
  the 600 s time limit.

- **Grid Builder: a plant whose connection is not in the data stays in the
  network.** A plant that no line reaches (its connection line is not
  mapped) sat on a bus of its own, and the isolated-component clean-up
  dropped it with its generation. So did a plant on a piece of network the
  clean-up drops: a 69 kV piece that lies inside one node becomes a bus
  without lines when the network is reduced. PyPSA-Eur and PyPSA-Earth give
  every plant to the nearest bus of the network they keep, with no distance
  bound inside the country, and the Grid Builder now does the same. The
  units of a plant no line reaches move to the nearest bus of a component
  with lines, and the generators, batteries and electrolyzers of a dropped
  component move to the nearest bus that is kept (among the voltage levels
  of a reduced node, the level nearest their own). No line is added, the
  build report names each unit with its MW and the distance, and a node the
  move leaves without a bus is pruned like one the clean-up empties. From
  the plants in the data, the build of one island system kept 5,253 of 6,281
  MW, that of another 797 of 1,098 MW (one plant of 296.5 MW, 8 km from the
  network that is kept) and that of a third 6,391 of 6,459 MW; each now
  keeps all of it. `drop_isolated_components` returns the moves under
  `"_moved"`, and `ParseResult.emptied_nodes` holds the nodes a build left
  without a bus.

- **Grid Builder: a direct-current link is built as direct current.** OSM
  tags a DC line or cable `frequency=0`, and the builder read direct current
  from `line=dc` only. The four DC links of one country were therefore AC
  lines: they ended on AC buses of a near voltage (a 250 kV DC line on a 275
  kV bus), five transformers were inferred at their ends and cable landings
  (250/66, 275/250 and 500/200 kV, 7,200 MVA), the level-2 reduction merged
  them into the AC network, and two islands they join were one synchronous
  area. Direct current is now read as PyPSA-Earth and PyPSA-Eur read it (a
  `frequency` within 0.1 Hz of zero, two conductors per circuit) and built
  as PyPSA-Earth builds it. A DC line ends on DC buses, apart from the AC
  buses of the station: no AC line, substation, transformer, plant or demand
  uses them. Each end of a link takes a converter to the AC bus of the
  closest voltage within the station merge radius; a DC bus two lines meet
  at (a cable landing) takes none. The converter is rated as the DC lines it
  serves unless a `power=converter` feature of the station gives a `rating`,
  and it follows a station without lines to the bus where its lines arrive.
  The level-2 reduction keeps a DC bus apart from the AC buses of its node
  and folds each chain of DC lines into one DC line between its end points
  (PyPSA's `simplify_links`), with the smallest capacity of its parts over
  their summed length. A `power=converter` feature that no DC line reaches
  (a back-to-back station) has no DC side in the data: it is left out and
  named in the build report, and a converter without a `rating` no longer
  carries 100 MW. That country now has its four DC links with a converter at
  each of their eight ends, and one island (170 buses) is a synchronous area
  of its own, joined to the next by two of them; the five island systems of
  the accuracy bench, which have no DC line, build the same network as
  before.
- **Grid Builder: a DC line without a rating takes a DC estimate.** A DC
  line whose data give no `rating` took the thermal estimate of an AC line
  of its voltage (√3 × V × I of the AC line type × 0.9 per circuit), about
  three times what a link of that voltage carries: the four links of one
  country, none of which has a `rating` in OpenStreetMap, added up to 10,288
  MW for the 3,200 MW they are built for (600, 300, 1,400 and 900). It now
  takes V × 1.638 kA per circuit, which is how PyPSA-Earth rates a DC line
  in its line mode (`i_nom × v_nom × num_parallel` of PyPSA's "HVDC XLPE
  1000" type): 819, 410, 1,638 and 655 MW, 3,522 MW in all. A `rating` in
  the data still wins, and the converters at the ends of a link follow its
  lines. The third link stays above its 1,400 MW because OpenStreetMap tags
  it at the 500 kV it was designed for, not the 250 kV it runs at.
- **Hydro is not committed in unit commitment.** A reservoir hydro unit was
  committed like a thermal one: an on/off status, start-ups, a minimum
  stable output (`min_power`, 0.1 by the Grid Builder's default) and minimum
  up and down times. A hydro unit starts and stops in minutes and its water
  has no marginal cost, so that status was a tie without cost that the
  branch and bound could not close: a 48-hour dispatch of one system went
  from 37 s (root node) to 590 s (1,155 nodes) when nine more hydro units
  entered it, and to 6 s with their minimum output at zero, for the same
  cost and load shed. Hydro now has no status, as in GenX (a minimum flow,
  no commitment) and PyPSA-Eur (commitment of OCGT, CCGT, coal, lignite and
  nuclear only): it is dispatchable, holds reserve and counts in the
  generation N-1 with all its available power, as a unit that is always
  online, and its `min_power`, `start_up_cost`, `min_up` and `min_down` are
  not applied. The flow a reservoir must release at least is
  `reservoir_min_release`, met by generating or spilling. The results file
  holds no `gen_status` or `gen_startup` dataset for a hydro unit.
- **Line losses follow r·F² at low flow.** The quadratic loss of a line was
  approximated by three equal segments of its rating in the dispatch
  (`pwl_loss_segments: 3`) and two in the master problem and Benders
  (`pwl_loss_segments_master: 2`): the first one loses `r × rating / 3` per
  MW, in proportion to the flow, not to its square, and most island lines
  carry less than a third of their rating. On the 48-hour unit-commitment
  windows of three island systems the losses were 38 %, 71 % and 126 % above
  `r·F²` of the lines' own flows, and the system with 71 %, short of
  generation, shed 1,029 MWh (1 % of its demand) more than it needs to. The
  segments are now placed by error tolerance, as PyPSA places its loss
  secants: each one stays within `pwl_loss_tolerance_mw` (0.01 MW by
  default) of the curve, or within 10 % of it once that is wider, so a line
  has as many segments as its rating and resistance need (at most 20; about
  7 on a 200 MW line with R = 0.1 p.u., one on a short, lightly loaded
  line). The losses are now 6 % to 9 % above `r·F²`, for 4 % to 17 % more
  columns in the five windows and the same solve times. The formulation is
  otherwise unchanged: the flow split in two directions, the half-loss split
  at the ends and the loss repair. PyPSA's own formulation (one loss
  variable on the signed flow, its default 1 MW tolerance) was measured on
  the same windows and not adopted: at 1 MW the first secant is wider than
  the capacity of half of these lines or more and the cap PyPSA puts on the
  loss cuts their flow (the system with 126 % shed 13,150 MWh instead of
  602), and at 0.01 MW it was no faster and shed 47 % more there. The master
  problem and Benders place their segments the same way. With two equal
  segments, one-year masters of three systems (with candidate PV, wind,
  engines and batteries) overstated the losses by 80 %, 271 % and 930 %, and
  a five-year master of the last by 1,002 %; now by 8 % to 36 %, the larger
  figures on the lightly loaded lines of the last. The master with 271 %
  builds 3 % less PV, the five-year master 2 % less PV, 6 % more wind and 5
  % less battery power. Each barrier solve of the five-year master took
  about as long (2,946 s against 3,194 s for the first), but the loss repair
  took one more round: 7,941 s against 5,713 s in all.
- **A saved project keeps relative paths to its own files.** A demand or
  availability file inside the project's folder was saved with its
  absolute path (the Grid Builder writes them so), and the project could
  not be moved to another folder or machine until it was exported. Paths
  under the project's folder are now saved relative to it.

- **Grid Builder: a substation keeps its own bus.** Each substation shared
  an existing bus of its voltage within the general 5 km snap, so two
  substations of one voltage less than 5 km apart became one bus, and the
  lines of the one absorbed ended at a point with no bus. An untagged line
  between two such substations then took the default medium voltage, with a
  transformer at the other end. A substation now shares a bus only within
  the station merge radius (1 km by default). A substation the data gives
  no line still joins the nearest substation with lines within 5 km, so its
  generation stays in the network, and the build report names each one with
  the distance. A bus at a line end whose lines all ran inside the station
  (their two ends merged into one) is removed instead of getting a
  transformer and a share of the node's demand.

- **Grid Builder: the systems of a project no longer replace each other's
  demand and availability files.** The demand step wrote
  `demand_<node>.csv` and the build `<generator id>_availability.csv` into
  folders every system of the project shares, so two systems with a node of
  the same name kept one file, and both had the demand of whichever was
  forecast last. The nodes the naming leaves as `Node 17`, `Node 18`, ...
  repeat in every system built in a project. The file names now carry the
  system (`demand_<system>_<node>.csv`,
  `<system>_<generator id>_availability.csv`). A system built before keeps its
  files as they are; forecast its demand again to separate them.
- **Grid Builder: demand and availability files go to the project's folder.**
  The wizard looked for the project's path on its own window, which has none,
  so every file went to `demand/` and `availability/` under the directory the
  Studio was started from, whatever project was open, and only reached the
  project when it was exported. They are now written under the folder the
  project was loaded from (the working directory only for a project with no
  file yet).
- **A line added between two buses reloads on them.** `GuiModel.add_line`
  given bus ids kept node endpoints. The save wrote the right bus indices,
  but on reload the Studio wired each end to the node's default bus, so in a
  node with several voltage levels a 69 kV line came back on the 138 kV bus
  (20 of 30 new lines in one rebuild). The line now takes the buses as its
  endpoints, and the loader follows a line's saved bus index when its end is
  a node.
- **Equivalent lines run at their buses' frequency.** The Grid Builder's
  node-mesh reduction and its reconnecting lines left the 50 Hz default on
  the lines of a 60 Hz system (all 187 base lines of one system and 190 of
  another). The model does not use a line's frequency, so results do not
  change; the SLD and the grouping of parallel lines did.
- **A fossil plant listed under two fuels is built once.** The Grid Builder
  kept a GEM or WRI plant next to the OSM one when the sources disagreed on
  the fuel, as they do for plants converted to gas: GEM lists one plant as
  four natural-gas units (85 + 85 + 410 + 410 MW) 100 m from OSM's 990 MW
  fuel-oil plant. An OSM fossil plant (gas, oil, coal) now also covers
  another source's fossil plant of another of these fuels within 500 m. On
  the data of five island systems this drops 38 duplicate records (5,400 MW,
  4,214 of them in one system) and keeps the distinct plants of other fuels
  farther away (a power barge 529 m from a steam plant). Renewables still
  need the same fuel.
- **Grid Builder: no transformer between two separate substations.** The
  build tied every two buses of different voltage within 1 km (chained) with
  an auto-transformer. Two separate substations then got one that does not
  exist: a 230/138 kV 800 MVA unit between two of them gave the 450 MW of
  the plants at one a path to the 138 kV network. A transformer is now
  inferred between buses within 300 m of each other (one substation), or
  within the merge radius when the network does not connect the two levels
  any other way. On one system 19 of 21 remain.
- **Demand goes to a node's delivery level.** The demand split shared a
  node's demand among all its buses and weighed a bus without transformers
  by its voltage, so a 230 kV line crossing a node took up to 62 % of its
  demand in one system and 345 kV buses 25-62 % in another. Only the node's
  lowest voltage level that carries lines or hosts no generation takes
  demand now; its other buses get 0, and a bus without transformers counts
  as the mean of those with them. Systems built before keep their shares
  until the demand step is applied again.
- **Grid Builder: a substation tagged "distribution" gets the voltage of its
  lines.** Above a 60 kV floor the fetch dropped every
  `substation=distribution` without a voltage tag, taking 11 of the 69 and
  138 kV substations of one island, a 138/69 kV one among them. The tag is
  no voltage: such a substation is now built, and takes the voltage of its
  lines (one of them comes in at 69 kV); only a pole-mounted
  `minor_distribution` one is still dropped. A substation with no line in
  the data cannot be connected, and the build does not invent lines: the
  report now names the substations it dropped for that reason (eleven on
  that island, five of which were dropped silently before), for a correction
  to add their lines.

- **Studio: a run with Console Verbose set to High starts.** The project
  was written with `logging.console_level: high`, a value the
  configuration does not accept, so the run stopped at once with
  `invalid_config`. High is written as `debug`, which it already meant
  (the Studio runs it with `--verbose`), and a configuration with `debug`
  opens with High selected.

- **Grid Builder: the report of dropped components lists what it drops.**
  It also counted generators and batteries, always 0: the units of a
  dropped component move to the nearest bus the network keeps and are
  listed apart.
- **The Grid Builder no longer takes a thermal fleet out in the same
  weeks.** Its synthetic thermal profiles held each unit's planned
  maintenance as a window chosen by the unit's position in the list: half
  the fleet in April and half in October, in the same six weeks. On five
  island systems that took 33–58 % of the thermal capacity out at once. A
  thermal profile now holds only the availability outside maintenance. The
  maintenance goes to the interruptions calendar: **Schedule maintenance**
  places it for the whole fleet, largest unit first, where the system's
  demand leaves the most margin. On the same systems at most 12–22 % is out
  at once, and 4–12 % of the maintenance falls in the quarter of the year
  with the highest demand. A plant of several units is maintained one unit
  at a time. A mean availability with no room for the maintenance weeks now
  shortens the maintenance; the profile used to fall short of the mean
  without a word. Profiles written before keep their maintenance windows;
  generate them again before scheduling the maintenance on the calendar.
- **`esfex validate` fails on a simulated system without demand** (error
  `no_demand`), as the Studio's validation and the run already did. It
  used to report such a case as valid.
- **Undo no longer copies the demand series.** Every edit of the Studio's
  model took an undo snapshot holding a copy of every node's hourly demand.
  On a system of 88 nodes (19.3 M values) 30 edits took 17.7 s and 3.2 GB,
  and a scripted rebuild of a few hundred edits reached 9.5 GB. The
  snapshots now share the series, which the state only ever replaces whole:
  the same 30 edits take 0.3 s and no extra memory, and an undo 0.04 s
  instead of 2 s.
- **A project saved from the Studio keeps following the fuel prices.** The
  loader prices a generator or a candidate technology whose `fuel_cost` is
  0 from the `fuels` block and adds the non-fuel O&M adder to a generator's
  `maintenance_cost`. Opening and saving a project in the Studio wrote those
  derived values into the file. The next load kept them, so a later change
  of fuel price no longer reached those units. The Studio now shows and
  saves the file's values. A project saved before keeps the frozen values;
  set them back to 0 to have them derived again.
- **Interior-point solves no longer stall on tiny availabilities.** An
  availability below 0.001 (a solar plant at dawn) was the coefficient of a
  capacity row far below the model's others; on a representative-day master
  of 0.9 M rows, 272 such values made HiGHS's barrier (HiPO) stall at a 4 %
  gap in every solve. Availability below 0.001 now reaches the master and
  the dispatch as 0: HiPO converged in each of five solves of that master,
  in about 290 s instead of 690 s, to the same objective.

- **A HiGHS dispatch window that stops short is solved again with the dual
  simplex.** A window whose barrier stopped with "no progress" was solved
  once more with IPX, which stalled again in each of 59 windows of one run,
  and a window whose last iterate was infeasible was not retried at all: its
  year had no dispatch. Every `OTHER_ERROR` is now retried, the master's
  with IPX as before and a dispatch window's with the dual simplex, which
  solved each of six such windows in 10-16 s. The retry starts cold: HiPO
  leaves a basis behind, from which the dual simplex skipped presolve and
  took 90-565 s per window (5-12 s cold, 16 windows), which doubled the
  5-year run.

- **Dispatch windows are numbered from 1 in every message.** The progress
  bar counted from 1, while "not optimal", "solved", the solver's warnings
  and the exported `window_infeasible_y<year>_w<window>.lp` counted from 0,
  so one failed window read as two.

- **A HiGHS master that stops with "no progress" is solved again with IPX.**
  HiGHS's barrier can stop short of its tolerances on a large master and,
  with crossover off, return its last iterate (`OTHER_ERROR` with a feasible
  point); the myopic run then stopped. Such a master or dispatch window is
  now solved once more with IPX alone and crossover off. On one master HiPO
  stopped 1.5 % above the optimum after 12 min and IPX reached it in 24 min;
  crossover and simplex failed after 68-112 min.
- **A dispatch with primary energy is faster.** A 48-hour window of a case
  of 136 nodes (5 fuels, 540 routes) takes 7.7 s, it took 11.0 s (4.0 s
  without primary energy). A fuel is modelled at a node only for what the
  node does with it: no tank level where there is no tank, no shortfall
  where nothing burns it, nothing at all where the fuel can be neither
  stored, shipped nor used. The tank levels carried to the next window are
  read in one call, not one per tank. Each hour's shipment is its own
  variable, so the barrier's factor is half as dense. The results are the
  same apart from the shipments above.

## [0.4.0] — 2026-11-20

### Highlights

- **A plan and its dispatch now agree.** The master problem models what the
  dispatch runs: the CO2 budget, converters, links, the fuel chain and
  electrolyzers, battery maintenance, reservoir inflows, critical days, line
  losses and the RE target path of myopic planning. Each year's total cost
  is the sum of its components, and the stochastic master is a real
  two-stage model.
- **ESFEX can be driven from scripts and agents.** `esfex validate`,
  `esfex run`, `esfex summary` and `esfex info` print one JSON object with
  `--json`, and their exit codes say how the run ended. Unknown
  configuration keys are reported. A run ends with a summary of its warnings,
  results files record what wrote them, and an interrupted myopic run can be
  resumed.
- **Why the master built something.** The results hold the binding
  constraints of the master, their duals and the annuities paid for each
  build. `esfex summary` reports them.
- **Line losses.** The dispatch and the master model DC line losses and
  repair their linearisation. The results record the losses and the bounds
  of the repair.
- **Unit modelling.** Clustered unit commitment (`num_units`), `unit_size`
  on candidate technologies, NPV-based retirement of existing units, battery
  ramp limits, and converter minimum power.
- **The Studio in five languages.** The Studio, the Grid Builder and the web
  views (map, single-line diagram, dashboard, charts) are translated into
  Spanish, French, Portuguese and Japanese. The Validate dialog has a
  realism check, and projects remember their results.
- **Primary energy can be trusted.** A fuel shortfall costs at least ten
  times the fuel, the fuel price is the one configured, a unit's fuel use
  follows its own efficiency, tanks lose fuel only when a loss is given,
  and a year of dispatch no longer runs out of memory.
- **The ESFEX article is published.** Soto Calvo M, Lee HS. *SoftwareX*
  2026;36:103244, [doi:10.1016/j.softx.2026.103244](https://doi.org/10.1016/j.softx.2026.103244).
  `CITATION.cff`, the README and the documentation cite it.
- **HiGHS 1.16 (HiGHS.jl 1.27) is supported.**
- **Results differ from 0.3.0.** Many costs were missing or counted twice,
  and several units were read wrong: ramp limits are a fraction of capacity
  per hour, CO2 factors are per MWh of fuel, reserves are headroom. See
  *Changed* and *Fixed*. Configuration keys that were removed are reported
  as unknown keys.

### Known limitations (planned for 0.5)

- The line-loss repair keeps the line directions of the first solve: the
  check that releases them is implemented but off, because on a real case it
  made the master 2.5 to 10 times slower.
- A dispatch with primary energy is slower: on one case a year takes about
  2.7 times as long as without it.
- On large LP master problems, HiGHS's interior-point solver can stop with
  "ipm no progress". See the solver guide's section on large LP master
  problems; a commercial barrier solver is the reliable choice there.

### Added

- **Translations for the web views.** The map, the single-line diagram,
  the dashboard and the result charts are web pages, and had no way to show
  translated text. `esfex.visualization.web_i18n` gives every page the
  strings of the `web` section of the translation files: scripts call
  `_t("web.<page>.<key>", {params})`, and static HTML marks text with
  `data-i18n="web.<key>"`. A language change reaches pages already open.
  `tests/test_js_i18n_coverage.py` checks that the keys exist and lists the
  texts still written in English in the pages
  (`tests/js_untranslated_baseline.json`, which may only shrink).

- **Electrolyzer hydrogen fills the hydrogen tank.** With the primary-energy
  model on and a fuel source named `Hydrogen`, the hydrogen of every
  dispatch electrolyzer now flows into that fuel's tank at its node (in
  tonnes, scaled by the tank's storage efficiency like any inflow), so
  hydrogen-fuelled units and non-electric hydrogen demand run on it. The
  electrolyzers used to be a plain load whose hydrogen was only reported,
  and hydrogen units drew on fuel supply or the shortfall penalty. The unused
  `PrimaryEnergyInput` fields `h2_production_hourly` and `electrolyzer_config`
  must now be `nothing` (an error says so), and the primary-energy block no
  longer carries its own unused electrolyzer variables.

- **Every electrolyzer is dispatched, and its results are exported.** Only
  the first entry under `electrolyzers` reached the dispatch; the others
  were ignored, and no electrolyzer result was kept. All entries are now
  modelled (`PowerSystemInput` takes a vector, `electrolyzers`; the single
  `electrolyzer_config` keyword is still accepted), and each one's power
  (MW) and hydrogen output (kg/h, the conversion of the primary-energy
  hydrogen balance) are kept in `YearResults.electrolyzer_power` /
  `electrolyzer_h2` and written to the HDF5 file as
  `electrolyzer_power/{name}` and `electrolyzer_h2/{name}`.

- **Unknown configuration keys are reported.** A misspelt or obsolete key
  (`min_up_time` for `min_up`) used to be dropped without a trace. It is
  still ignored, but `load_config` now logs a warning for each one with its
  full path (`systems.North.generators.gas_1.dorop`) and keeps the list in
  `ESFEXConfig.unknown_keys`; `esfex validate` prints it, and the Studio's
  validation lists the keys under a new *Configuration* category. Keys the
  loader translates are not reported: upper-case aliases, flat `dc_*` /
  `DC_*` keys, penalty keys in any case, legacy `unit_*` / `bat_*` units,
  the Studio's `_gui_*` / `_technologies` / `_equipment_buses` metadata,
  `visual_scaling`, `_geo_assets`, `plugins` and `solver.options`.

- **`esfex plugin install --git URL --trust-host`.** Git hosts outside
  github.com, gitlab.com, bitbucket.org, codeberg.org and git.sr.ht were
  always refused on the command line, because the CLI had no way to confirm
  them as the Studio's dialog does. `--trust-host` is that confirmation.
- **`Orchestrator.run(master_only=True)`** stops after the master problem and
  leaves its decisions in `Orchestrator.master_solution`.

- **Realism check in Validate.** The Validate dialog has a new **Realism**
  category that runs the plausibility and operability checks that until now
  were only reachable from Python: probable duplicate plants (same name, or
  same fuel within 15 km; info), installed capacity more than twice the peak
  demand (info), and a max-flow test of whether the line, transformer and
  converter ratings can deliver the peak demand from the generator buses
  (warning).
- **N-1 "Apply in" setting.** Global Settings > N-1 Security has checkboxes
  for the simulation modes that get the N-1 constraints (`apply_to_modes`).
  Studio projects used to fix this to unit commitment with no way to change
  it; new projects now default to both modes, like a YAML file.
- **Per-line reactance per km.** `transmission_lines_geo` entries accept
  `reactance_per_km` (Ω/km). When a line has no `reactance_pu`, its reactance
  is derived from its length with this value instead of
  `dc_power_flow.reactance_per_km`. The Studio line form's Reactance per km
  field, which was saved but dropped on load, now has this effect.

- **The master problem holds the CO2 budget, models converters and link
  flow costs, and starts units when the dispatch commits them.** The master
  had none of these, so it planned for a cheaper system than the dispatch
  then ran:
  - **CO2 budget.** Each system's annual `co2_budget` now holds in every
    planning year of the master, as in the dispatch: the emissions of the
    representative days (or TSAM periods), scaled to the year like their
    cost, may exceed the budget only at that system's
    `penalties.co2_budget_violation` per tonne. A multi-system run keeps one
    budget per system over its own nodes.
  - **Converters.** AC/DC and frequency converters carry power in the
    master's representative days as in the dispatch, at their
    `variable_cost`. A converter with `invest_max_power` > 0 can be expanded
    at its `invest_cost` ($/MW, plus `fixed_cost` $/MW/year); the MW built
    are added to its `rated_power_mva` in the dispatch from the year they
    are built (myopic years see earlier builds). In a merged run the
    master's converters join nodes, not dispatch buses.
  - **Inter-system link flow cost.** An electrical inter-system link with
    `cost_per_mw_km` costs `distance_km` × `cost_per_mw_km` per MWh it
    carries in the master (new `TransmissionLineGeo.cost_per_mw_km`, set on
    the merged master's link). The field used to be ignored by the merged
    run, so a link with a large placeholder value now carries that cost.
  - **Start-ups.** With `master_problem.use_uc_in_dispatch: true` the master
    gives each thermal or hydro unit with a start-up cost or minimum power a
    continuous online capacity: output between `min_power` × online
    capacity and online capacity, and one `start_up_cost` for bringing the
    whole unit online. The master stays an LP; minimum up and down times
    are left to the dispatch.

- **Six more stochastic multipliers change the plan.** The Studio offers
  again, and the model now applies, `penalty_co2_budget_violation`,
  `bat_maintenance_cost` (batteries and battery technologies only, on top
  of `maintenance_cost`), `gen_start_up_cost` (only acts with
  `use_uc_in_dispatch`), `converter_invest_cost`, `converter_variable_cost`
  and `transmission_cost_per_mw_km` (the flow cost of inter-system links;
  shown as "Inter-system link flow cost (per MW·km)"). They were dropped
  with a warning because the master had no term they could scale.

- **The master plans the fuel chain and electrolyzers.** With primary energy
  on, the master now runs the dispatch's fuel model on each representative
  day (or TSAM period): the same fuel prices, import costs, supply limits,
  tanks, routes, non-electric demand and penalties. On these days tanks are
  cyclic and shipments arrive the same day. It builds fuel storage per node,
  route capacity and electrolyzer power within the `fuel_infrastructure`
  expansion limits and `invest_max_power`, charging overnight costs at the
  build year. Electrolyzers draw power at their bus, with their fixed,
  variable and water cost, and fill the node's `Hydrogen` tank. Benders cuts
  carry the new capacities. The master had no fuel model, and electrolyzers
  could not be built at all.

- **Stochastic fuel and electrolyzer multipliers.** `fuel_import_cost`,
  `penalty_loss_of_fuel_supply`, `fuel_storage_invest_cost`,
  `fuel_transport_cost` (route transport cost and route investment), and
  `electrolyzer_invest_cost`, `electrolyzer_fixed_cost`,
  `electrolyzer_variable_cost` and `electrolyzer_water_cost` are back in the
  Studio's scenario multiplier catalog. They now scale the master's fuel
  block. Before, they were dropped with a warning. `fuel_cost` and
  `fuel_price_growth` now also scale the fuel prices of the fuel balance.

- **Cost of N-1 security.** `n1_security_cost` was always 0: the dispatch
  never computed it. With the new option `n1_security.compute_security_cost`
  (Studio: Global Settings → N-1 Security → *Compute N-1 Security Cost*),
  each operational window that has N-1 constraints is solved a second time
  without them, and the objective difference is reported as
  `n1_security_cost` (YearResults, the HDF5 `n1_security_cost` dataset and
  the `n1_security/security_cost` attribute). The re-solve copies the solved
  model, primary-energy block and user constraints included, with the N-1
  slacks free of charge. It roughly doubles the solve time, so it is off by
  default, and the field stays 0 when it is off.

- **Scheduled outages of electrolyzers, fuel tanks and fuel routes.**
  Outage windows of type `electrolyzer`, `fuel_storage` and `fuel_route`
  were accepted but had no effect. Now, in absolute horizon hours like the
  other types: an `electrolyzer` window scales the unit's rated power; a
  `fuel_storage` window (`element_id` = fuel, optional `node`) takes the
  fuel's tank out of service, locking its contents in proportion to the
  outage (frozen at availability 0, so the node's fuel only passes through)
  with its minimum levels suspended; a `fuel_route` window (`element_id` =
  the route's `route_id`) scales the route's capacity in each
  primary-energy period by the period's mean availability. In a merged
  multi-system run, electrolyzer ids follow the `{system}__{key}` renaming
  and a tank window without a node covers only its own system's nodes.
  Unknown electrolyzer or fuel ids are reported at load time, unknown route
  ids when the run reaches the window.

- **Fuel burnt per unit in the results (`fuel_for_power`).** With the
  primary-energy model on, `YearResults.fuel_for_power` holds the fuel each
  fuel-coupled unit burns per step and node (`{unit: [node x step]}`, fuel
  units per step; committed steps of each rolling window), and the results
  file stores it as `primary_energy/fuel_for_power/{unit}`. The field was
  declared but never filled. `PrimaryEnergyAdapter.get_results()` returns it
  as `fuel_for_power` (keyed by generator index).

- **Warning for stochastic multipliers that have nothing to scale.** A
  scenario multiplier other than 1 whose term the configuration lacks used
  to be accepted without a trace: `gen_start_up_cost` without
  `master_problem.use_uc_in_dispatch` (the master models start-ups only
  then), the fuel-chain and electrolyzer keys (`fuel_import_cost`,
  `fuel_transport_cost`, `fuel_storage_invest_cost`,
  `penalty_loss_of_fuel_supply`, `electrolyzer_*`) with primary energy
  off, and `transmission_cost_per_mw_km` when no line or electrical
  inter-system link has a `cost_per_mw_km`. `load_config` now logs a
  warning naming the scenario, the key and the reason (development mode,
  `master_problem.stochastic` on, first system's scenarios: the ones the
  master uses).

- **Battery ramp limits, fixed cost, reserve flag and availability profile.**
  These battery fields were read from the configuration and then ignored
  (and every battery held reserve). They now apply in the operational
  dispatch and in the master problem alike, including the Benders
  subproblems:
  - `ramp_up` / `ramp_down`: how fast charge or discharge power may rise /
    fall per hour, as a fraction of `MaxChargePower` / `MaxDischargePower`
    (× `resolution_hours` per step). 0, the new default, means no limit. A
    rolling window starts from the charge and discharge at the end of the
    previous window's committed part (the first window of each year starts
    free).
  - `fixed_cost`: fixed O&M in $ per MW of `MaxDischargePower` per year
    (it was labelled $/MWh). The master charges it every year on the power in
    service (within the battery's lifetime, or its life-extended MW); each
    dispatch window charges its share of the year, reported in
    `fixed_om_cost`.
  - `reservable`: only reservable batteries hold static and dynamic reserve
    (and count in the preventive N-1 cover). Their headroom now uses the
    degraded, available discharge power; in the master a retired battery
    whose life is not extended no longer counts its nameplate power as
    reserve.
  - `Availability`: the profile multiplies the battery's charge and
    discharge power (and the power it offers as reserve) each hour.

  Battery technologies take the same five fields; the master applies the
  availability and ramp limits to the batteries it builds and charges the
  fixed cost on the power built, and the batteries it hands to the dispatch
  keep them (they were always reservable, with no ramp limit or fixed cost).
  The Studio battery form has a *Provides reserves* checkbox and shows the
  fixed cost in $/MW·yr.

- **Converter minimum power.** `min_power_mva` of AC/DC and frequency
  converters was never read. With unit commitment in the dispatch
  (`unit_commitment` mode or `use_uc_in_dispatch`) a converter is now either
  off or carries at least `min_power_mva` in one direction (an on/off binary
  per direction and step); the energy prices are recovered with those
  binaries fixed. Economic dispatch and the master problem (LP) still ignore
  it.

- **The results file records what the master built units cost to run.**
  `system_configuration/technologies/technology_{i}` now carries the
  technology's `fuel_cost`, `fixed_cost`, `maintenance_cost` and
  `start_up_cost`, and `battery_technologies/battery_technology_{i}` its
  `maintenance_cost` and `fixed_cost` (string-encoded per-node lists, like
  `invest_cost`). The `generation/{name}` dataset of a unit the master built
  (`Investment <technology>`) carries a `rated_power` attribute, its MW in
  service in the year per node; `battery_discharge/{name}` of a built
  battery carries its power in service the same way.

- **NPV-based retirement of existing units in `esfex run`.** A new system
  setting `npv_retirement` (off by default), with
  `npv_retirement_max_iterations` (default 5) and
  `npv_retirement_threshold` (default $0), makes a `development` run retire
  the existing generators and batteries that do not pay for themselves:
  after the master solve, each unit's NPV is computed from the solved plan
  (a generator earns `base_lcoe` on the MWh the master dispatched it on the
  representative days, scaled to the year; a battery earns
  `npv_annual_return_rate` × its power investment cost × its MW in service;
  both pay what the master charges them: fuel or fuel price, maintenance,
  CO2 price, start-ups, fixed O&M, life extension and decommissioning,
  discounted as the objective is). Units below the threshold are retired for
  the whole horizon (no capacity, no life extension, no fixed O&M, their
  `decommissioning_cost` paid once in the first year) and the master is
  solved again, until no new unit falls below it or after the maximum
  rounds; the log lists each round's units and NPVs. It works with the
  monolithic master, Benders, the stochastic master (probability-weighted
  NPV), each annual master of a myopic run (a unit retired one year stays
  retired, without paying its decommissioning again) and before MGA. The
  retired units leave the dispatch, and the results file lists them in a
  new `npv_retirements` group (unit, node, year, NPV, round, MW). The
  Studio shows the three
  settings and `npv_annual_return_rate` under the system's General settings.
  Off, runs are unchanged. The retired generators count in the yearly
  `retirement_gen_{g}` attributes of the results file (and in
  `YearResults.retirements`, the plugins' `post_master_problem` hook and the
  run summary) from their retirement year on, each retired node in full;
  their MW in service (`rated_power` of their `generation/` and
  `battery_discharge/` datasets) is 0 and the dashboard charges them no
  fixed O&M. Batteries have no retirement attribute in the results file;
  their NPV retirements are listed in `npv_retirements`.

- **Clustered unit commitment (`num_units`).** In unit commitment each
  generator at a bus was one on/off unit: a derated fleet whose availability
  was below `min_power` could never be committed, a 2 × 250 MW plant could
  not run one unit, and an isolated 8 MW diesel plant could not follow a
  2 MW night load. Generators now have `num_units` per node (integer ≥ 1,
  default 1). With more than one unit the dispatch commits a whole number of
  them (`gen_status` is an integer 0..N): each unit has `rated_power / N` MW,
  its own minimum output (`min_power` is a fraction of one unit), start-ups
  and minimum up/down times, and the availability is the share of units
  available (output ≤ rated × availability, units online ≤
  ceil(N × availability)). `start_up_cost` stays the cost of starting the
  whole plant, so a unit start costs `start_up_cost / N`. Spinning reserve
  and the N-1 headroom count the capacity of the units online. With
  `num_units: 1` the model is unchanged (same binary formulation, same
  objective). Economic dispatch and the master problem (LP) ignore it. The
  formulation is documented in Operational Dispatch (GEN-6). The Studio
  generator form has a **Units** field, saved and loaded with the project;
  merging generators in the Grid Builder adds their units up.
- **`unit_size` on candidate technologies.** Capacity the master builds
  reaches the dispatch as `ceil(MW at the bus / unit_size)` identical units
  (default 0: one unit, as before). An existing plant that the master keeps
  only in part (a partial life extension) keeps the whole units of its
  original size that fit in that capacity.

- **Investment annuities in the master results.** `MasterProblemResult` has a
  new field `annuity_cost_by_year`, and the master adapter's result dict a
  key `annuity_cost_by_year`: the investment annuities paid in each year
  (undiscounted), which is what the objective charges.
  `total_investment_by_year` is unchanged: the overnight cost of the
  capacity built that year, which is what the annual budget limits. The
  solution summary in the log shows both.

- **`ESFEX_BENDERS_DEBUG_LP`.** Set to `1`, Benders writes the master and
  subproblem LPs that fail in its first five iterations
  (`benders_master_failed_iter<i>.lp`, `benders_sp_failed_y<y>_d<d>_iter<i>.lp`)
  to the run's `<output>/logs/` folder. Every verbose Benders run used to
  write them to hard-coded files in the system temp folder (`/tmp`), where
  they piled up. Without the variable no LP is written.
  `run_benders_decomposition` takes the folder as `debug_lp_dir`.

- **`ESFEX_MASTER_DEBUG_LP`.** Set to `1`, the runner writes the
  perfect-foresight master problem to
  `<output>/logs/master_problem_debug.lp` before solving it (for inspection
  or the LP-level sensitivity analysis). The LP used to be written on every
  perfect-foresight run, which for a large system took GB and minutes before
  the solve (one case: 1.9 GB, about 13 minutes); without the variable no
  master LP is written.

- **Myopic yearly costs comparable with perfect foresight.** Each myopic
  year's master charges only the annuities of what that year builds. The
  log now reports each year's cost as its objective plus the annuities it
  pays on the capacity earlier years built and still within its lifetime,
  and the sum over the years at the end
  (`Orchestrator.myopic_year_costs`). Reporting only: the optimisation is
  unchanged. The master result has a new `annuity_streams` field (build
  year, life, annuity per year) behind `annuity_cost_by_year`.

- **Warning for `min_annual_increment` above `max_annual_increment`.** The
  RE floor then rises faster than the renewable share may grow and is
  missed every year (its shortfall paid). The loader logs a warning and the
  Studio validation lists it under *Configuration* (not with a maximum ≥ 1,
  which switches the cap off).

- **Solver guide: large LP master problems.** A new section recommends
  barrier without crossover (Gurobi `Method: 2`, `Crossover: 0`) for large
  multi-year masters, with its trade-offs.

- **Julia version mismatch warning.** At startup ESFEX warns once when its
  Julia project's `Manifest.toml` was resolved with a different Julia minor
  version than the one juliacall runs (for example a Manifest written by the
  `julia` on the `PATH`, 1.12, loaded by juliacall's 1.11). Such a Manifest
  may fail to load or install. The installation troubleshooting guide
  explains how to use one Julia for both (`PYTHON_JULIAPKG_EXE`).

- **Line losses are in the results.** The dispatch's DC loss model loses
  energy on the lines, but the losses appeared only in the runner's DEBUG
  window balance. Each year's HDF5 scenario now has `line_losses`
  `(num_nodes, hours)` in MW (half of each line's loss at each of its two
  end buses, as the bus balances take it, summed over the node's buses),
  and the year's total `transmission_losses` (MWh) is in `summary_results/`,
  `global/summary_results/` and the scenario attributes
  (`YearResults.line_losses` / `transmission_losses`, `extract_solution`'s
  `line_losses` per bus). The energy-flow Sankey shows these losses; for
  older files it still estimates them from the nodes' loss factors or as
  2 % of the flows.

- **One model clock for every hourly series.** A new key,
  `temporal.model_clock`, sets the time base of all hourly series of a case:
  hour 0 is 1 January 00:00 on that clock, a fixed offset from UTC with no
  daylight saving time, the same instant at every node and in every system
  (also across inter-system links). `auto` (the default) is the standard
  offset of the time zone holding the most demand (by node count until
  demand is known); an IANA zone (`Europe/Madrid`) is used at its standard
  offset, and `UTC` or a fixed zone such as `Etc/GMT+5` work too. Node time
  zones come from the node coordinates (new dependency: `timezonefinder`); a
  node at sea gets the offset of its 15° longitude band, with a warning. The
  tools that write series resolve `auto`, convert to the clock and record
  it: the Grid Builder (weather availability and the demand forecast), the
  Solar PV and Wind workflows and the `availability_generator` plugin
  (`--update-config` writes the key; the Studio stores it in the global
  settings, where a new **Model Clock** field shows and edits it). A run
  logs the clock, and the node time zones when there are several. A case
  that does not record its clock (every case written before this release)
  runs as before, with a warning that the time base of its series is
  unknown; existing files are not converted.

- **The master models the critical days.** The representative days (and TSAM
  periods) are chosen to match the year's mean demand and renewable energy,
  so they never include a cloudy, windless day. In one myopic run the hourly
  dispatch then shed 0.2 to 1.1 % of the yearly demand on such days (at
  night and in the early morning, mostly October to December) while every
  master planned no shortage. Every master (monolithic, TSAM, stochastic,
  MGA and each annual master of a myopic run) now also models
  `master_problem.critical_days` critical days (default 3, 0 = none): the
  days of the horizon with the largest net load, the horizon-mean demand
  over its mean minus the renewable supply over its mean, the renewable
  profiles weighted by the capacity behind each (existing renewables plus
  the candidates' `invest_max_power`). They are chosen once, like the
  representative days, so every planning year models the same dates; they
  skip the representative days and are `min_day_separation` days apart. Each
  stands for one day of the year; the representative days (or TSAM clusters)
  share the rest, reweighted so the year keeps their demand and renewable
  energy. The log lists their dates. In that case they are 20 Mar, 31 May
  and 20 Oct, the last one in the spell where the dispatch shed most.
  Benders models the representative days only (the log says so).

- **Solver options for the master problem only.** The master problems used
  the dispatch's `solver.options`, so a setting meant for the large master
  LP (Gurobi barrier without crossover, for example) also applied to every
  small dispatch window. The new `master_problem.solver_options` (same
  format) is merged over `solver.options` for every master solve:
  monolithic, TSAM, stochastic, MGA, myopic, the NPV-retirement re-solves,
  and the Benders master and subproblems. A key there replaces the same
  option of `solver.options` however it is written (`method: barrier` or
  `Method: 2`); the other options still apply. The dispatch keeps
  `solver.options`. The Studio keeps the key when it opens and saves a
  case (it has no editor for it).

- **Lines and transformers from a bus to itself are reported.** A branch
  whose two ends are the same bus carries no flow, and the model drops it;
  only the Studio validation said so. Loading a configuration now logs one
  warning per system naming those lines and transformers (an
  equipment-to-bus link drawn on one bus is not counted, as in the Studio).
  The Studio still reports them as errors.

- **An annual operating budget for the dispatch,
  `max_annual_operating_cost`.** A new, optional system key ($/yr, off by
  default) caps the money the dispatch pays to operate in a year: fuel,
  maintenance, start-ups, fixed O&M, electrolyzer, converter and line-flow
  costs (with primary energy, the fuel bought and transported); modelling
  penalties, battery degradation and the CO2 price are not spending. The runner
  gives each rolling window what is left of the year's budget in proportion
  to the demand of its committed hours, and carries what those hours spent,
  so a window that spends less leaves more to the next ones. Spending above
  the budget costs 1000 $ per $ (`OPERATING_BUDGET_PENALTY`): above it, a
  unit with a variable cost above VOLL / 1001 is dearer than shedding the
  load, so fuel the budget cannot pay for becomes unserved energy, as in a
  fuel shortage. The excess (money) and its penalty are reported in the cost
  breakdown and the HDF5 file (`operating_budget_excess`,
  `operating_budget_penalty`, per year), and the runner warns for each year
  that goes over the budget. The Studio's system form has a field for it
  (0 = off).

- **`budget_scope: total` for the master's budget.** With the new system key
  `budget_scope` set to `total` (default `investment`), each build year's
  budget row in the master holds the overnight investment plus the money
  that year spends on operation: what the representative days or TSAM
  periods pay, scaled to the year (fuel, maintenance, start-ups, converter
  and line-flow costs, primary-energy fuel and electrolyzers), plus fixed
  O&M, life extension and decommissioning. Modelling penalties (unserved
  energy, reserve, inertia and N-1 shortfalls, curtailment, RE shortfall,
  SOC and spillage, fuel shortfall, slacks), battery degradation and the CO2
  price (a transfer to the state) are not in it. Same slack at 10 $ per $. A build that cuts the year's fuel bill by more than its cost
  then makes room in the budget. Monolithic, TSAM, stochastic (scenarios
  weighted by probability), MGA and myopic masters support it; Benders does
  not, so with `total` the monolithic master is solved instead, with a
  warning. The Studio's system form has a *Budget Scope* choice.


- **Data sources and licences.** A new `DATA_SOURCES.md` at the top of the
  repository, and the documentation page *Reference → Data Sources &
  Licences*, list the third-party data and code shipped with ESFEX, with the
  licence of each and the attribution and citation its terms ask for: the
  demand density model's grids (NEX-GDDP-CMIP6 climate normals, CC0;
  WorldPop 2020 population counts, CC BY 4.0; Natural Earth land area,
  public domain; UN energy balances from UNdata, Statistics Canada table
  25-10-0029-01 and EIA SEDS for the electricity-use context), Studio's
  Natural Earth country outlines, the GPW v4 and gridded-GDP rasters
  downloaded from the ESFEX data release, and the JavaScript libraries
  bundled with Studio (D3, elkjs, Leaflet, Leaflet.draw, plotly.js,
  xterm.js). The README, the documentation home page, the Demand Density
  Model page and the Demand Forecast workflow page link to it.


- **Projects remember their results.** The Studio saves the project's last
  results file (from its last successful run, or the one opened with
  File > Load Results…) as the top-level key `_last_results`, relative to the
  configuration's folder when the file lies under it. Only the Studio reads
  it; `esfex run` ignores it without reporting an unknown key. Opening a
  project whose results file still exists enables **Results** and
  **Sensitivity** and offers, without blocking, to open the results; nothing
  is loaded until you accept, since a results file can be several GB. A
  results file that no longer exists is forgotten without an error.

- **Export Project can include the results.** When the project has a results
  file, Export Project asks whether to include it (off by default; the dialog
  shows the file size). Included results go into the bundle's `results/`
  folder, uncompressed, and Import Project restores them together with the
  remembered file.

- **ESFEX can be driven from scripts and agents.** `esfex validate`, `esfex run`
  and `esfex info` take `--json`, and the new `esfex summary` command reads a
  results file (`--json` too). A `--json` command prints exactly one JSON
  object on stdout (everything else, Julia's and the solver's output
  included, goes to stderr) with `"schema": "esfex.<command>/1"`, `"ok"` and
  `"errors"`, each error with a `code`, the YAML `key` it is about, a
  `message` and a `fix` hint. Exit codes: 0 success, 1 invalid case or failed
  run, 2 usage error. The same functions are in the new `esfex.api` package
  (`validate_case`, `summary`, `system_info`, `collect_warnings`,
  `read_warnings`, `read_master_diagnostics`), plain Python that returns
  JSON-ready data, imports no Qt and does not start Julia. New guide page
  "Using ESFEX from Scripts and Agents".

- **`esfex summary RESULTS.h5`.** Per year: the cost and its components, with
  a check that they add up to the total; the RE share against the year's
  target; load shed (energy, hours, peak); curtailment (energy, share of the
  renewable energy available); emissions; what the master built (MW, MWh by
  technology) and retired; capacity in service by fuel; storage; transmission
  losses and the loss-repair bounds when the file records them. Then the
  run's warnings and the master's binding constraints and paid slacks
  (`/diagnostics`). `--year` and `--section` narrow it. It reads attributes
  and two small datasets per year, never the generation time series, so it
  is quick on multi-GB files; files written by older versions are read too.

- **End-of-run warnings summary.** A run (`esfex run`, the Studio, or
  `Orchestrator.run()` from Python) now collects the warnings and errors it
  logs, the Julia models' `@warn` lines included, groups them by kind
  ("Generator 'pv' has 3 hours ..." and "Generator 'wind' has 7 hours ..."
  are one kind) and ends with a summary such as "9 warnings in 7 kinds: 3×
  ..., 1× ...". The default `basic` console hid warnings entirely, so a run
  could finish "successfully" with problems nobody saw. The groups are
  written to the new `/diagnostics/warnings` group of the results file (also
  when the run fails) and kept in `Orchestrator.warnings_summary`.

- **`esfex validate` names the YAML key of each error and checks the data
  files.** A loader error now says where it is
  (`systems.North.generators.pv.rated_power`) instead of only the field name
  (`'min_power'`); `ConfigLoadError.issues` lists every problem with its key
  path. `validate` (and `run --dry-run`) also checks that the demand files
  and every `availability_file` exist, resolved as the run resolves them; a
  missing one used to show up only once the run reached it.

- **`esfex info --json`.** Versions, Julia and sysimage, every solver with
  `installed` and `licensed` (Gurobi and Xpress: whether a licence file is
  where the solver looks for one; the file is never read), data assets and
  paths, in a fraction of a second: Julia is started only with `--probe`.
  `esfex info --no-probe` gives the same quick view as text.

- **Results files record what wrote them.** New root attributes
  `esfex_version`, `solver` and `config_file`.

- **Why did the master build this? Binding constraints, duals and paid
  slacks are recorded per master year.** After each master solve (each year
  of a myopic run, the single solve of perfect foresight) ESFEX now groups
  the model's rows by constraint family (RE target, RE growth cap,
  curtailment cap, annual budget, capacity adequacy, CO2 budget, build
  limits, hourly capacity, reserves, storage…, with the constraint catalog's
  codes) and reports which of them bind, their largest and summed dual (the
  cost of tightening the constraint by one unit, in $ of that year), the
  rows with the largest duals by name, and every slack or penalty variable
  the plan pays for (RE shortfall, budget overrun, adequacy shortfall,
  curtailment above the cap, CO2 violation, and the representative days'
  load shed and reserve shortfalls scaled to the year) with its amount,
  price and cost. A few INFO lines sum it up in the log, e.g.
  `Master 2025 binding: Annual budget (investment) (10 $/$, at its penalty)`
  and `Master 2025 paid slacks: Budget overrun $11,000,000 at 10 $/$
  ($110,000,000)`, and the full record is written to the results file under
  `/diagnostics/master/year_{YYYY}/{binding,top,slacks}` (perfect foresight:
  rows without a year in `all`), readable with
  `esfex.io.master_diagnostics.read_master_diagnostics`. Until now the only
  way to see why the plan looked as it did was to rerun with the master LP
  exported. A dual of a row with its own slack is measured per unit of that
  slack, so an unattainable RE target shows exactly its
  `FRE_penetration_loss` and the curtailment cap its excess price per MWh. Not
  recorded for Benders or MGA/SPORES runs; a master without duals (integer
  variables) reports its tight rows only. New Julia functions
  `master_diagnostics` and `master_paid_slacks`, adapter method
  `MasterProblemAdapter.diagnostics()`. Documented in the master-problem
  guide ("Why did the master build this?"), the HDF5 output schema and the
  constraint catalog ("Families in the binding report").

- **An interrupted myopic run can be resumed.** A myopic `development`
  run (`master_problem.planning_mode: myopic`) of a large system takes
  hours, and a crash, a kill, a lost solver licence or a reboot at year 18
  used to lose all of it. The run now keeps a checkpoint next to its results
  file (`<results>.checkpoint.json`), rewritten in one step after every
  master year it plans and every year it dispatches: the capacity each year
  built per technology and build year, the retirements and NPV-based
  retirements, the fuel and electrolyzer capacity, the RE shares, annuities
  and yearly costs, the master plan once every year is planned, the fuel
  tank levels carried into the next year, the warnings so far, and a
  fingerprint of the case (a hash of the configuration and the size and
  SHA-256 of every input file it names). `esfex run -c CASE --resume
  [RESULTS.h5]` (default: the newest results file of the case in the output
  directory) drops what the interrupted run wrote of the year it did not
  finish, restores the state and continues from the first year not
  completed, appending to the same results file; the result is the one the
  uninterrupted run gives. It refuses, with exit code 1 and a structured
  error (`--json`: `status` `resume_refused`, `errors[].code`), a file
  without a checkpoint, a run that completed, a perfect-foresight or
  operations run, other `--years` / `--start-year`, and a case whose
  configuration (except `logging` and the solver's `verbose`, `threads`
  and `time_limit`), input files or ESFEX version changed;
  `--force-resume` lets those last differences through with a warning each.
  `--resume --dry-run` only reports whether and where the run would resume.
  `run --json` reports `resumed_from` (the first year solved) and `resume`.
  From Python: `Orchestrator.run(resume_from=..., force_resume=...)` and
  `esfex.io.checkpoint`. The results file records `planning_mode` and the
  checkpoint's name in its root attributes. The Studio has no resume button
  yet.

- **Bounds of the line-loss repair, in the log and the HDF5.** The first
  solve, with lines free to lose more than the PWL loss of their flow, is a
  relaxation of the model with exact PWL losses: its objective is a lower
  bound, and the repaired solve an upper bound. Each master solve and each
  dispatch year now logs both and their gap (INFO above 0.1 %, DEBUG
  otherwise; the dispatch sums its windows and gives the largest window
  gap), and the HDF5 scenario attributes hold them:
  `master_loss_repair_{lower_bound, objective, gap, rounds, linearised,
  released}` (of the master solve that planned the year; not under MGA or
  Benders) and `dispatch_loss_repair_{…, gap_max, windows,
  windows_repaired}`. Julia: `loss_repair_bounds(model)`. A large gap
  measures how much energy the lines discarded in the first solve, not the
  distance of the plan from the optimum (one master: 1.53 G$ against 5.77
  G$).

### Changed

- **Simplification level 2 keeps the voltage levels.** The node-mesh
  reduction collapsed each node to one bus and dropped every transformer:
  220 and 110 kV lines met on the same bus, and the single-line diagram of a
  reduced case showed no transformer. Each node now keeps one bus per
  voltage level that carries lines, joined by its own transformers (combined
  in parallel per level pair). A bus at a level without lines, such as a
  generator terminal, joins the nearest kept level; a level the data does
  not connect to the rest joins the node's highest one, and no transformer
  is invented. The single-line diagram draws each node as one substation
  with its voltage levels and transformers. On a case of 10 nodes the
  dispatch network grows from 10 to 35 buses and 40 transformers. The
  dispatch takes about 20 % longer and sees the congestion and losses inside
  the nodes. The master is unchanged.

- **The old master fuel-infrastructure variables are replaced.** The
  master's fuel storage and transport investment variables had a cost but no
  effect (no constraint used them and the adapter passed no routes). They are
  removed with `PrimaryEnergyInvestmentConfig`, the `pe_configs` /
  `transport_routes` fields of `MasterProblemInput` and the
  `add_primary_energy_investment_*` functions. Fuel storage, routes and
  electrolyzers are now built by the master's fuel block (see "The master
  plans the fuel chain and electrolyzers" under Added), which reads
  `storage_investment_cost`, `max_storage_investment_per_node` and
  `max_transport_investment_per_arc`.

- **Each system keeps its own CO2 budget.** When several systems were
  simulated together, the merged system took the first system's
  `co2_budget` for all of them and the largest `co2_budget_violation`
  penalty: in a two-island case every tonne the main island emitted over
  its budget was priced at the small island's 500 $/t, and the small
  island's emissions counted against the main island's budget. The
  dispatch now adds one CO2 budget constraint per system, over that
  system's nodes, with that system's `annual_budget`, `enabled` flag and
  `penalties.co2_budget_violation`. Single-system runs are unchanged. The
  master problem applies the same per-system budgets (see "The master
  problem holds the CO2 budget…" under Added).

- **Primary energy: one fuel tank per node, balanced every hour.** The fuel
  model had two storage layers, a periodic balance and an hourly tank, tied
  together by slack variables. Fuel shipped along a route entered only the
  periodic balance, so generators and non-electric users at a node fed by
  transport ran on the penalised shortfall; non-electric use was counted in
  both layers (50 units in a tank served 25 of non-electric demand); and the
  periodic shortfall sat on the consumption side, where it acted as a sink.
  Each fuel now has a single tank per node:
  level = previous level + (local supply + arriving shipments) × storage
  efficiency − fuel drawn − departing shipments, and the fuel drawn plus the
  shortfall must cover the fuel for power and the non-electric use of each
  hour. Periods keep the supply limits, the non-electric demand per sector
  and the route shipments; a period's shipment leaves evenly over its hours
  and arrives after the route's transit time (now counted in time steps,
  no longer rounded to whole periods), less transport losses. Fuel arriving
  in an hour can be used in that hour, so a shortfall now means fuel is
  really missing. The periodic storage levels, their linking slacks and the
  periodic shortfall are gone (so are `penalties.coupling_slack_penalty`
  and the `pe_coupling_slack_cost` result, see "Penalties that priced nothing
  were removed" under Changed), and
  `total_loss_of_supply` is the hourly shortfall. Route capacity per period
  now uses the period's real length when `resolution_hours` > 1.
- **Scheduled interruptions happen once, in absolute horizon hours.**
  `start_hour`/`end_hour` of an outage window were taken as hours within
  the year, so a window repeated in every simulated year and a
  `start_hour` of 8760 or more never applied. They are now horizon hours
  (hour 0 = 1 January of the base year, 8760 h per year), as documented.
  The new `recurring: true` repeats a window every year at the same hours
  of the year (also in the Studio calendar, "Repeat every year"). This
  applies to generators, batteries, lines, transformers and converters.
- **Fuel-source disruptions use horizon hours.** `disruption_start_hour` /
  `disruption_end_hour` (and `fuel_source` interruptions) were compared with
  the step numbers of each dispatch window, so the cut hit the start of
  every window and never the hours entered. They are now absolute horizon
  hours, located with the window's year and start hour; a `fuel_source`
  interruption is applied in the dispatch windows it overlaps.

- **Life extension of units with `invest_cost` 0 is no longer free.** The
  master prices a life-extended MW at `invest_cost × life_extension_cost_factor`
  per year, and existing units default to `invest_cost` 0 in the Studio, so
  they could be kept forever at no cost. Where the cost is 0 at a node, it
  is now taken from the candidate technology with the same fuel and type
  (for batteries, the battery technology named by `technology`, else the
  first one). A unit with no candidate stays free and is named in a warning.
- **`life_extension_cost_factor` is applied.** The master always used a
  hard-coded 0.3; it now uses the system's value (default 0.20).
- **Myopic planning follows the RE target path.** Each one-year master
  targeted the RE share reached the year before, so `TARGET_RE_PENETRATION`
  never entered a myopic run. Each year now targets its point on the
  perfect-foresight path (initial share → target over the horizon, steps
  clamped to `MIN_ANNUAL_INCREMENT` / `MAX_ANNUAL_INCREMENT`); the increment
  bounds still start from last year's share.
- **Sector priorities in load shedding.** In the dispatch, a sector's shed
  load was not capped by its demand, so all unserved energy was booked to
  one sector and priced at the cheapest (or, where sector data was missing,
  the dearest) multiplier. In the master's representative days, the
  sectoral shed was an extra injection next to the bus's load shedding, so
  a day could shed up to about twice its demand and the plain-VOLL load
  shedding absorbed every MWh, ignoring criticality. Both models now split a
  bus's shed into per-sector amounts capped by each sector's demand plus an
  unclassified remainder (demand that no sector covers) priced at VOLL;
  sectors cost VOLL × criticality, cheapest first.
- **Missing availability profiles.** A `Renewable` generator or technology
  without `availability_file` (reservoir hydro excepted) runs at capacity
  factor 1.0 every hour; this is now logged once per unit at startup. A
  configured profile that cannot be found now stops the run with the unit
  and path named: a generator used to be dropped from the dispatch, and a
  technology crashed with a `KeyError`.
- **`LOSS_DEMAND_TRHESHOLD` is deprecated.** It was passed to the model but
  no constraint used it. It is no longer passed, the Studio no longer shows
  or writes it, and old case files that contain it still load.

- **Every stochastic scenario multiplier in the Studio changes the plan.**
  The Studio's scenario form offered 32 multiplier keys, but the model knew
  only 10 names, so the loader dropped the rest: only the demand growth and
  discount rate multipliers reached the model. `ScenarioMultipliers` now has
  a multiplier for each cost the stochastic master charges: besides the
  existing ten, `gen_fixed_cost`, `gen_decommissioning_cost`,
  `bat_decommissioning_cost`, `bat_invest_cost_power` and
  `bat_invest_cost_capacity` (both on top of `invest_cost_storage`),
  `penalty_loss_of_load`, `penalty_loss_of_reserve`, `penalty_curtailment`
  and `penalty_fre_penetration`. The Studio offers exactly these. Keys
  written by earlier Studio versions are translated on load and save
  (`gen_fuel_cost` and `fuel_price` → `fuel_cost`, `gen_maintenance_cost` →
  `maintenance_cost`, `transmission_invest_cost` →
  `invest_cost_transmission`, `fuel_price_growth_rate` → `fuel_price_growth`,
  `penalty_co2_cost` → `carbon_price`, `gen_invest_cost` → both technology
  investment costs). Keys that act on the same multiplier multiply, with a
  warning. Keys for costs the master problem does not have are dropped with
  a warning, and the Studio no longer offers them: start-up, electrolyzer,
  converter, fuel import, fuel storage and transport investment, battery
  maintenance, cost per MW·km, and the loss-of-fuel-supply and CO2-budget
  penalties. A loaded project shows only the multipliers its file sets.

- **The detailed `demand` dataset is always `[node, step]`.** The scenario
  `demand` in `detailed_results/year_YYYY_threshold_0/` was transposed to
  `(nodes, hours)` only when the run had more hours than nodes; a
  unit-commitment run on a large network (for example 24 h on 72 nodes)
  kept `(hours, nodes)`. It is now always `(nodes, hours)`, like every
  other per-node dataset, and carries the attribute
  `dimensions = "nodes x hours"`. The results viewer, the SLD,
  `esfex.load_results()` and the financial analysis read both new and old
  files (`esfex.io.exporter.demand_node_hours()`); in old files the number
  of time steps decides the axis. `/demand/year_YYYY_base_demand` keeps its
  `(hours, nodes)` layout.
- **`rooftop_solar_config`: unused fields are optional.**
  `systems_per_node`, `avg_system_size`, `initial_adoption`,
  `max_adoption` and `adoption_rates` were required by the schema although
  the runner never passes them to rooftex. They now default to `null`; the
  documentation marks them, and `performance_ratio` and the cost fields,
  as not used by the runner.

- **Every modelled year has 8760 hours, leap years included.** The master
  problem counted 8784 h in leap years (`hours_per_year`), while demand
  and profiles are read in 8760-row years. For a leap year the master
  picked its representative days from rows starting at (y−1)·8784
  instead of (y−1)·8760, one day late per earlier year and running into
  the next year, and the annual scaling of operating costs, CO2 budgets
  and fuel supply limits used 8784 h in leap years. Now `hours_per_year` is
  always 8760, in Python (`hours_for_year`) and Julia (`hours_in_year`).
  Feb 29 rows of leap-year input data are dropped when demand,
  availability and inflow files are read (found from the calendar that
  starts at `date_start`; a file of exactly 8784 rows is always taken as
  one leap year), and date labels skip Feb 29, so every year runs from
  1 January to 31 December in the results viewer.
- **Year labels follow `date_start`.** A run always labelled its years
  from 2025, whatever `date_start` said, because the CLI did not pass a
  start year. Years are now labelled from the year of `date_start`, and
  the new `esfex run --start-year YYYY` option (and `start_year=` in
  `Orchestrator.run()` and `esfex.run()`) relabels them; the date labels
  then start on `date_start`'s day and time in that year. `date_start`
  still does not select rows: demand is read from the first row.

- **Bus roles you set are kept.** Every save re-derived each bus's role from
  the topology, so a role picked in the bus form was overwritten. A role you
  pick is now marked as yours (saved in `_gui_layout.user_set_bus_roles`) and
  kept on save and reload; the demand-fraction repair never gives demand to a
  `connection` bus you set and counts a `mixed` bus you set as a demand bus.
  Buses whose role you have not touched are still repaired from the topology.
- **Generation N-1 "Percentage" reserve works.** With Reserve Type =
  Percentage, the generation N-1 constraint requires headroom of
  `generation_reserve_percentage` × the system demand of each step (no unit
  excluded). Before, the setting was ignored and the largest-unit rule was
  always used. The "Fixed MW" choice, which the schema rejects, is removed.
- **Grid Builder simplification levels 0–2.** Levels 2, 3 and 4 of the build
  step ran the same equivalent-network reduction under labels that described
  an older pruning scheme. The build step now offers 0 (cleanup), 1
  (aggregate equipment and parallel lines) and 2 (equivalent network, one
  bus per node); scripts passing 3 or 4 get level 2 as before.
- **Min. System Inertia field.** The system field labelled "Inertia Limit
  Threshold (frac)" is an absolute MW·s requirement; it is now labelled in
  MW·s and accepts values above 1.
- The per-line Base Impedance field is removed from the line and
  inter-system link forms (unused since Z_base is derived from the line
  voltage and `ac_power_flow.base_mva`).

- **CO2 of generation is per MWh of fuel.** `fuels.*.emission_factor`
  (IPCC-style values such as 0.202 t/MWh for gas, as the Grid Builder
  writes them and the primary-energy block applies them) was applied per
  MWh of electricity by the dispatch, the master and Benders: emissions,
  the CO2 cost and the CO2 budget were short by the unit's efficiency
  (about 2.5× at 40 %). Output is now divided by the unit's `eff_at_rated`
  at its node; a unit without an efficiency uses the factor as is.
- **Per-unit bases of the DC network.** `dc_power_flow.base_impedance` was
  used both as Z_base (Ω), to turn a line's length into reactance, and as
  S_base (MVA), for the DC flow and losses. S_base is now
  `ac_power_flow.base_mva` (default 100, so flows and losses are unchanged
  by default) and a line without `reactance_pu` gets
  length × `reactance_per_km` / (V²/S_base) with its own voltage, the
  convention of the Grid Builder's per-unit values; it used a fixed
  100 Ω at every voltage. `base_impedance` is ignored (with a warning when
  set). The master's node links carry the parallel reactance of the lines
  they stand for; they used the fuel transport distance (or 0.01 p.u.).
- **Reserves are headroom, not energy.** Static and dynamic reserves no longer
  enter the power balance as demand; they are kept as spare capacity on the
  committed units. Runs with reserves dispatch less generation, fuel and CO2
  than before.
- **Stochastic master problem is a real two-stage model.** Each scenario now
  has its own representative-day operation with the common investment plan,
  and the scenario multipliers (demand, fuel, maintenance, CO2 price,
  investment costs) change the plan. `demand_growth` acts as an annual factor
  (demand × `demand_growth`^(year − 1)). A warning is logged if Benders is
  selected, which ignores the scenarios.
- **CO2 cost now affects planning.** The master problem charges `co2_cost` ×
  fuel emission factor (`fuels.*.emission_factor`) in its operating cost, on
  representative days and with TSAM, so a CO2 price can change what is built.
- **Transmission corridor cost is charged once**, at the higher of the two end
  nodes' `transference_invest_cost`, instead of once per direction. The master
  problem builds more transmission than before.
- **Ramp limits are a fraction of capacity per hour.** With `resolution_hours`
  > 1 the limit per step is `ramp × resolution_hours` (at most the full
  capacity). A ramp of 0 now means no limit, new Studio generators default to
  1.0, and the Studio labels say pu/h instead of pu/min.
- **Minimum up/down times are in hours** and are converted to time steps
  (`ceil(hours / resolution_hours)`).
- **Unserved demand is bounded by the demand on its bus** in every
  formulation, so load shedding can no longer act as a virtual generator.
  Reported shedding can be higher than before where it used to hide a real
  shortfall.
- **Rolling horizon:** default `overlap_hours` raised from 6 to 24; an overlap
  must be shorter than the window; the last window of each year has a soft
  end-of-year battery SOC floor.
- The perfect-foresight master problem no longer applies a hidden 2 %/year
  demand growth; demand comes from the demand file only.
- The master problem's per-node capacity adequacy counts imports up to the
  transfer capacity of the node's lines.
- With TSAM, the master problem charges reserve and inertia shortfalls like
  the representative-day master.
- **Preventive N-1 now takes effect.** Its shortfall was never added to the
  objective, so `n1_security` did not change the dispatch. It is now charged
  at `loss_of_reserve_static`, and generation N-1 is a headroom test: the
  other units (online ones in unit commitment) and batteries must be able to
  replace the largest unit's output. Runs with N-1 enabled commit more
  capacity than before.
- **Transmission losses in planning, and a sound linear model.** The master
  problem and Benders now apply `loss_model` (with `pwl_loss_segments_master`
  segments for `pwl`); their node links had no resistance and the network
  ignored the setting, so planning was lossless. Each link now carries the
  equivalent resistance of the bus-level lines between its nodes, so
  multi-node plans favour local supply more than before. `loss_model: linear`
  loses a fraction `resistance_pu` of the flow in either direction; it used
  to create energy on flows leaving a line's lower-index end. Line resistance
  is divided by `num_circuits`, like the reactance, so multi-circuit lines
  have lower losses than before.
- **Development-mode transmission investment in the dispatch is bounded and
  charged.** `tf_inv_*` (used when the dispatch itself runs in `development`
  mode, e.g. `PowerSystemAdapter` without `mode`, or `esfex.solve_dispatch`)
  had no upper bound and no cost, so any line could be built for free. It is
  now limited by `transference_invest_max` and charged
  `transference_invest_cost`, as in the master problem.
- **Energy balances use the step length.** With `resolution_hours > 1` the
  CO2 budget counted emissions in MW instead of tonnes, the EV fleet SOC and
  the SOC of new batteries in the master (and Benders) moved by MW instead of
  MWh, and the EV profiles were read hour by hour as if they were steps. All
  now scale by the step length and the EV profiles are averaged to it; the
  CO2 budget excess is charged once per tonne. Hourly runs are unchanged.
- **Flexible demand is shifted in the dispatch.** Sectors with `is_flexible`,
  `flexibility_ratio > 0` and `delay_tolerance > 0` can move up to
  `flexibility_ratio` of their demand per step by up to `delay_tolerance`
  hours, and the shift now enters the power balance (it used to change
  nothing). The flexible-curtailment "benefit", which lowered the objective
  without serving any less demand, is removed; `flexible_demand_benefit_ratio`
  is no longer used and `flexible_demand_benefit` in the cost breakdown is 0.
  `demand_shift_cost_rate` is charged per MWh and per hour moved.
- **Benders matches the monolithic master on renewables, and runs from the
  runner.** Its subproblems also capped each day's renewable output at the
  master's RE ratio, so with a low target renewables could not be used
  (with 0 % none was built); they now have a floor only. The runner's debug
  LP export no longer aborts Benders runs, and a one-node, one-step day no
  longer breaks the subproblem.
- **N-1 and SCOPF are soft and per physical line.** SCOPF generation N-1
  used the old form (others' output >= demand), which forced the largest
  unit to 0; it now uses the headroom test of preventive N-1. Corrective N-1
  lets every non-renewable unit re-dispatch within one step of its ramp, plus
  batteries. SCOPF line and generation constraints were hard (infeasible
  dispatch when unmet); their overloads and shortfalls are now priced at
  `loss_of_reserve_static`. Transmission N-1 and SCOPF read the flow of each
  physical line (they used the first circuit of a bus pair, with SCOPF also
  ignoring the line's direction). ACOPF line limits now apply scheduled
  outages and development-mode transmission investment.
- **Primary energy and EV inputs reach the model.** Non-electric fuel demand
  was about 1/12 of the configured annual demand; it now follows
  `non_electric_demand_growth` and `seasonal_factors` (it used 1 %/year and
  an even split), uses the month of the year (not of the window) and the step
  length. Non-electric CO2 used to be 0 (the fuel's `emission_factor` was not
  read). Unmet non-electric demand is priced per sector at
  `non_electric_demand_loss`. Coupled generators no longer pay `fuel_cost` on
  top of the fuel the supply chain buys, and fuel drawn from the tanks is
  charged at the fuel price (stored fuel is not free within a window). Fuel
  storage and transport are built
  by the dispatch's primary-energy block in development mode too, at the
  window's share of the annuity, and built capacity carries over to later
  windows (it was never kept, and the master never built any). A route
  without `route_id` gets `route_<index>` instead of disabling the block.
  The master plans with the EV charging load, and `EV_initial_soc` sets each
  window's starting fleet SOC (it was always 80 %).
- `ev_loss` defaults to the `loss_of_load` penalty (a warning is logged if it
  is set lower).
- Per-node `demand_fraction` values are rescaled to sum to 1 (with a warning).
- Grid Builder: the "Reconnect isolated" option is removed; island
  subsystems are kept as built from OpenStreetMap.

- **Only the master builds fuel infrastructure.** Each dispatch window used
  to build fuel storage and route capacity on its own, at an annuity × its
  share of the year, in `development` and `economic_dispatch` modes (and
  nothing with `use_uc_in_dispatch` or in `unit_commitment` mode). Now the
  master builds them, and each dispatch year receives the capacity in
  service that year as existing capacity. The master's built electrolyzer
  power is added to each electrolyzer's `rated_power`. A myopic master
  starts each year from what earlier years built. Runs without a master
  (`economic_dispatch`, `unit_commitment`) build no fuel infrastructure.
  The HDF5 file has a new per-year `master_fuel_capacity/` group, and
  `primary_energy/storage_investments` and `transport_investments` are no
  longer written. `pe_investment_cost` is always 0.

- **Fuel-coupled units pay the fuel price in the master too.** With primary
  energy on, the master's generators and candidate technologies that burn a
  modelled fuel now pay for it through the fuel balance (price + node import
  cost), as in the dispatch, and no longer pay their flat `fuel_cost`. Units
  with a fuel-cost curve keep their curve. This changes the master's plan
  wherever `fuel_cost` and the fuel prices disagree.

- The unused Grid Builder step class `GridMappingConnectStep` (the old
  "Step 5: Simplify & Aggregate") and its translation keys were removed.
  It was not reachable from the Studio.

- `BatteryConfig` accepts both `availability_file` and `Availability`
  (the docs said only the alias), and generators accept both names too
  (the docs said `availability_file` was ignored for generators).

- Lint: `ReductionMap` is imported for type checking in `bridge/adapters.py`
  (it was an undefined name in an annotation); the duplicate
  `_haversine_km` and unused imports in the Grid Builder steps, the
  adapters and the Studio serializer were removed.

- **Benders solves the monolithic problem exactly.** With
  `master_problem.solver_method: benders`, several differences from the
  monolithic master remained, so Benders could stop at a different plan or
  not converge:
  - **Converter fixed cost.** The Benders master rebuilt the yearly cost of
    existing assets by hand and left out the fixed cost (per MW and year) of
    converter capacity built, so it built converters the monolithic master
    finds too dear. It now uses the monolithic master's yearly asset cost.
  - **Benders-only investment rules removed.** The Benders master required
    renewable capacity to cover the RE target from average availability and
    battery energy to cover an estimated daily renewable surplus. The
    monolithic master has neither rule, so Benders built renewables and
    batteries it did not need (or found no plan at all). The RE ratio is
    already priced through the subproblems, and the cuts carry the value of
    every capacity.
  - **Curtailment limit is hard.** `max_curtailment_ratio` is a hard limit
    in the monolithic master but was soft under Benders (priced at
    `curtailment_excess_penalty`), so Benders overbuilt cheap renewables.
    It is now hard in the subproblems too. A plan whose renewable output a
    day cannot use within the limit gets a feasibility cut, and only plans
    that meet the limit count towards the upper bound.
    `penalties.curtailment_excess_penalty` is therefore removed.
  - **One cut per representative day.** Benders added one aggregated cut
    per year, so with a binding CO2 budget shared out among the days it
    stopped at `benders_max_iterations` above the optimum (0.16 % with 6
    days, 0.39 % with 12). Each representative day now has its own recourse
    variable and cut, and the same cases converge in 7 and 13 iterations.
  - **Warm-start cuts at the real capacity.** The warm-start cuts ran
    existing generators at their rated power, ignoring degradation and
    retirement, so a cut could bound the operating cost from above and the
    lower bound passed the upper bound (no convergence). They now use the
    capacity the subproblems give each unit.
  - **The result is one iteration's plan.** When Benders stopped at
    `benders_max_iterations`, it returned the investments of one more master
    solve together with the operating cost of the best iteration, so the
    reported objective was not what the reported plan costs. It now returns
    the best iteration's plan with that iteration's costs, also when it
    converges.

- **Benders falls back to the monolithic master for TSAM and user
  constraints.** The Benders master models neither TSAM periods nor
  investment-target custom constraints; it used representative days instead
  of `use_tsam` and dropped the user constraints without a word. With
  either, the run now solves the monolithic master and logs a warning that
  says why.

- **`master_problem.benders_lol_penalty_cap`.** Benders capped the
  loss-of-load penalty in its subproblems (default 1000 $/MW per step), so
  its objective and plan differed from the monolithic master whenever load
  was shed. The subproblems now charge the full `loss_of_load` penalty,
  like the monolithic master. A configuration that still sets the key gets
  the usual unknown-key warning.

- **Penalties that priced nothing were removed.** `penalties.curtailment`,
  `curtailment_excess_penalty`, `re_excess_penalty`, `coupling_slack_penalty`,
  `transport_congestion` and `storage_violation` loaded but had no term in any
  model (curtailed RE is priced by `curtailment_cost`, `max_curtailment_ratio`
  is a hard limit, and the fuel model has no congestion, storage-violation or
  coupling slacks). They are gone from the schema, the Julia inputs
  (`MasterProblemInput.re_excess_penalty`,
  `PrimaryEnergyInput.coupling_slack_penalty`, one positional argument
  fewer), the Studio's system form and the saved files, along with the
  `coupling_slack_penalty` deprecation warning and the always-zero
  `pe_coupling_slack_cost` entry of the cost breakdown (HDF5
  `cost_breakdown`). A configuration that still sets one of them gets the
  usual unknown-key warning; Studio projects saved earlier still open and are
  saved without them.

- **Unused SCOPF settings were removed.** `n1_security.scopf_max_iterations`
  and `scopf_violation_tolerance` were saved but never used (the SCOPF
  constraints are built in one pass). They are gone from the schema, the
  Julia `PowerSystemInput` and the Studio's Global Settings, together with
  their load-time warning; a configuration that still sets them gets the
  usual unknown-key warning. The Studio's checkbox is now labelled "Use
  SCOPF" (it was "Use Iterative SCOPF").

- **Battery fields that had no effect are removed.** `min_power`, `min_up`,
  `min_down`, `eff_at_rated`, `eff_at_min`, `start_up_cost` and `fuel_cost`
  are no longer battery fields: the loader no longer requires them (nor
  `ramp_up`, `ramp_down`, `fixed_cost`, now optional), the Studio form no
  longer shows them and saves projects without them. A file that still has
  them loads, with an unknown-key warning for each.

- **Settings that had no effect were removed.** They loaded (some were even
  required) but no model, solver or report read them:
  - `solver.scale_constraints`, with its Studio checkbox in Global Settings
    and in **File > Preferences**;
  - `dc_power_flow.base_impedance`, its flat `DC_BASE_IMPEDANCE` spelling and
    its load-time warning, and `systems_links[].base_impedance` (per-unit
    values use `ac_power_flow.base_mva` and V²/`base_mva` per line);
  - the system keys `loss_demand_threshold` / `LOSS_DEMAND_TRHESHOLD` and
    `flexible_demand_benefit_ratio`, and the always-zero
    `flexible_demand_benefit` term of the dispatch objective and of the cost
    breakdown (`CostBreakdown`, HDF5 `cost_breakdown`);
  - `meta_network.dynamic_transfer_pricing` and
    `meta_network.inter_system_loss_segments`;
  - `rooftop_solar_config.cost_per_kw`, `cost_reduction_rate` and
    `o_and_m_cost` (rooftop solar is behind the meter, with no investment to
    price), with their Studio fields;
  - `primary_energy_sources.*.storage_investment_cost`,
    `max_storage_investment_per_node` and `max_transport_investment_per_arc`,
    which the loader required (the master takes fuel storage and route
    investment from `fuel_infrastructure`);
  - `price_sensitivity` of the `electric_demand` sectors and of
    `non_electric_demand` (the Studio's node form loses the Price Sens.
    column);
  - the electrolyzer fields `technology`, `min_power`, `initial_age` and
    `degradation_rate` (the loader required the last three), with their
    Studio fields;
  - `risk.hazard_data_sources`, `risk.fragility_curves` and
    `risk.risk_criteria`; the Workbench classifies nodes with the fixed
    thresholds documented under *Risk classification*.

  A configuration that still sets one of them gets the usual unknown-key
  warning; Studio projects saved earlier still open and are saved without
  them.

- **Dead code removed.** The Julia multi-system master, which Python never
  built (`MultiSystemMasterInput`, `create_multi_system_master_problem`,
  `add_inter_system_constraints!`, `build_multi_system_objective!`,
  `InterSystemLink`, `SystemConfig`, `ExtendedMasterVariables`,
  `ExtendedMasterResult`), with the Python converters
  `convert_inter_system_link` / `convert_system_config`; the helper
  `esfex.models.integrate_rooftop_solar`, which no run called; and the unused
  `PrimaryEnergyInput` fields `investment_from_master`,
  `h2_production_hourly` and `electrolyzer_config` (three positional
  arguments fewer; the 20- and 17-argument short forms replace the 23- and
  20-argument ones).

- **`fixed_cost` of generators and candidate technologies is fixed O&M in
  $/MW·yr.** It was added to the per-MWh operating cost (dispatch objective,
  master representative days, Benders subproblems, the cost-ceiling
  constraint), so a unit that did not run paid no fixed O&M and the value
  acted as a variable cost. It is now charged, like the batteries'
  `fixed_cost`, on the capacity in service whether or not the unit runs:
  each dispatch window pays its share of the year (degraded rated power, 0
  past `life_time`, plus capacity a delayed retirement keeps), and the master
  and the Benders master charge it once per year, discounted like the other
  annual costs, on the same MW the dispatch then receives: existing units
  within their lifetime at their degraded power, life-extended MW, and the
  technology MW built, degraded and not yet retired. The master's yearly
  fixed O&M is therefore 8760 / window hours times a window's. Fixed O&M no
  longer changes the merit order. **Existing configurations must convert
  their values** (a former 5 $/MWh at a 50 % capacity factor is about
  22 000 $/MW·yr); typical values are 15 000–45 000 $/MW·yr. The Studio's
  generator form shows Fixed ($/MW·yr) with a tooltip, and the documentation
  examples use realistic values.
- **`gen_fixed_cost` scales every fixed O&M.** The stochastic multiplier now
  scales the fixed O&M of generators, technologies, batteries and battery
  technologies (it did not reach batteries) as a per-year cost of each
  scenario, instead of a per-MWh operating cost.
- **The loader's non-fuel O&M adder skips units with their own fixed O&M.**
  The adder (Lazard non-fuel LCOE, 20–60 $/MWh added to `maintenance_cost`)
  includes fixed O&M, so a generator with `fixed_cost` > 0 paid it twice. The
  adder stays a per-MWh cost, but is no longer applied to a unit with a
  `fixed_cost`, as it already was not to one with a substantial
  `maintenance_cost`; the log message says so.

- **Settings with no effect removed.** `primary_energy_sources.<fuel>.
  transport_cost` and `transport_losses` (route costs and losses come from
  `fuel_transport_routes`) and `non_electric_demand.<name>.is_flexible`,
  `flexibility_ratio`, `criticality` and `delay_tolerance` (the
  primary-energy model takes non-electric demand as a fixed annual demand)
  are gone; old files load with the unknown-key warning. The Studio's
  non-electric demand table keeps only Unit and Demand. The unused Julia
  function `recover_uc_duals!` (it read the commitment values after
  changing the model, so it could not work; runs use
  `recover_uc_duals_via_copy`) is removed.
- **`systems_links.loss_factor` is optional.** Only fuel-route links use it
  (route losses per 100 km, a missing entry is 0); a transmission link no
  longer has to carry it.

- **The dispatch's own investment code is gone.** A `development` run
  dispatches each year as `economic_dispatch` (or `unit_commitment` with
  `use_uc_in_dispatch`) on the master's builds, so the dispatch's
  development-mode investment (generator, battery power and energy,
  reservoir and corridor investment variables, their limits and costs, the
  per-node investment limits) could never run. It is removed, together with
  what only it read or wrote: the generator field `invest_max_power`, the
  battery fields `invest_cost_energy` and `invest_max_capacity` (new storage
  energy is built from `battery_technologies`), the result fields
  `gen_investment`, `bat_investment_power`, `bat_investment_capacity`,
  `transfer_investment` and `reservoir_invest_capacity`, the cost-breakdown
  entries `investment_cost` and `reservoir_invest_cost` of the dispatch, and
  the HDF5 groups `gen_investment_power/`, `bat_investment_power/`,
  `bat_investment_capacity/`, `reservoir_invest_capacity/` and the
  `transfer_investment` dataset of each year (they were always empty). A
  YAML file that still has these keys loads with the generic unknown-key
  warning. A battery's `invest_max_power` stays: it places the battery at a
  node in the master's representative days. In the Studio's Investment
  Portfolio a Generator entry now has only an Invest Cost column (it prices
  the unit's life extension), and a Battery entry no longer has the Energy
  Cost and Energy Max columns. A generator with only an investment limit at
  a node no longer gets a Studio instance there.

- **Electrolyzer `fixed_cost` is fixed O&M in $/MW per year.** The
  dispatch and the master charged it per MW and per hour (× the window's
  hours, × the hours of the year in the master), while the Studio labels it
  $/MW/yr, so a yearly figure entered there cost 8760 times too much. It is
  now $/MW·yr like the generators' and batteries' `fixed_cost`: each
  dispatch window pays its share of the year on the rated power (the
  master's builds included), and the master and Benders charge it once per
  year on the rated power plus the built power not yet past its
  `life_time` (× `electrolyzer_fixed_cost` in a stochastic scenario).
  Configurations that gave it per hour must multiply it by 8760.
- **Removed `convert_master_problem_result` and
  `convert_npv_iteration_result`** from `esfex.bridge.converters`. Nothing
  called them, and they read fields `MasterProblemResult` does not have
  (`gen_investment`, `bat_power_investment`, `bat_capacity_investment`), so
  they only worked against test mocks. `MasterProblemAdapter` converts the
  master's result itself.
- **Removed the delayed-retirement mechanism and
  `penalties.delay_retirement_per_mw`.** The dispatch could keep a unit
  scheduled for retirement in service at a penalty, but no run ever
  scheduled one (the `PowerSystemInput` field `pending_retirements` was
  never set from Python), so the penalty priced nothing. The field, the
  delay variables, `delay_retirement_penalty_per_mw` and the always-zero
  `delay_retirement_cost` entry of the cost breakdown (HDF5 and dashboard)
  are gone; an old file that still sets `delay_retirement_per_mw` gets the
  unknown-key warning. Retirement and life extension are decided by the
  master, as before.
- **Removed unused helpers:** `Orchestrator._apply_retirements_to_config`
  (never called) and `esfex.utils.adjust_investment_limits` /
  `adjust_transmission_parameters` (exported but used nowhere).

- **The dispatch's forced replacement was removed.** The operational dispatch
  created a `gen_forced_replacement` / `bat_forced_replacement` variable for
  each unit flagged in `PowerSystemInput.replacement_needed` /
  `bat_replacement_needed` and charged it a decommissioning cost plus 10 % of
  the unit's negative NPV, but no constraint used these variables, so they
  were always 0. Nothing in Python ever flagged a unit or passed an NPV
  either, so `npv_penalty_cost` was always 0. All of it is gone:
  - the `PowerSystemInput` fields `unit_npv`, `replacement_needed`,
    `bat_unit_npv`, `bat_replacement_needed`, `force_replacement_threshold`,
    `decommissioning_cost_gen`, `decommissioning_cost_bat`, `discount_rate`,
    `max_decommission_cost_per_mw` and `max_npv_penalty_per_mw`, and the
    adapter keyword arguments of the same names;
  - the variables, their objective term, the Julia function
    `update_npv_from_results!` and the per-unit
    `calculate_unit_npv(rated_capacity, ...)` method it used (the master's
    `calculate_unit_npv(result, input, ...)` stays);
  - the `npv_penalty_cost` entry of the cost breakdown (`CostBreakdown`, HDF5
    `cost_breakdown`, the dashboard's cost waterfall). Results written
    earlier still open; the old entry was always 0 and is ignored;
  - the system settings `max_npv_penalty_per_mw` / `MAX_NPV_PENALTY_PER_MW`,
    `max_decommission_cost_per_mw` / `MAX_DECOMMISSION_COST_PER_MW` and
    `force_replacement` / `FORCE_REPLACEMENT` (also unused by the master,
    whose `MasterProblemInput` loses the three matching fields), with their
    Studio fields under **Cost Limits**.

  A configuration that still sets one of these settings gets the usual
  unknown-key warning; Studio projects saved earlier still open and are saved
  without them.

- **`base_lcoe` and `npv_annual_return_rate` now take effect** when
  `npv_retirement` is on (they fed only Julia functions no run called). The
  docs no longer call them, or the NPV iteration, "Julia API only".
- **The Julia NPV API works on the solved plan.** `calculate_unit_npv`
  ignored its `result` (fixed capacity factor = mean availability × an
  efficiency field generators do not have, so it raised for any generator),
  and `force_unit_retirements!` did nothing, so `solve_with_npv_iteration`
  retired nothing. `calculate_unit_npv` now reads the units' operation and
  costs kept in `MasterProblemResult.unit_operation`
  (`extract_master_solution(...; unit_operation = true)`,
  `run_benders_decomposition(...; record_unit_operation = true)`);
  `retire_units(input, units)` replaces `force_unit_retirements!` (removed);
  `solve_with_npv_iteration` re-solves with the units retired and takes
  `solver = :benders`. New: `unit_npvs`, `extract_unit_operation`, the
  `UnitOperation` and `RetiredUnit` types and the `MasterProblemInput` field
  `npv_retired_units`.

- **The results file records every unit's capacity in service.** The
  `rated_power` attribute of each `generation/{name}` and
  `battery_discharge/{name}` dataset, written so far only for the units the
  master built, now holds every unit's MW in service per node in that year:
  for an existing unit, its rating after the master's retirements and life
  extension (development runs) or, without a master, degraded with age and 0
  past its `life_time`, as the dispatch charges its fixed O&M. Results files
  written before keep working: the readers fall back to the configured
  `rated_power` (`MaxDischargePower` for a battery) of the units without it.

- **Myopic NPV retirement values a unit over the rest of the horizon.** Each
  annual master of a myopic run valued an existing unit over that one year
  only, so a unit that loses money every year looked a horizon's worth less
  bad than in perfect foresight. Its NPV now covers its remaining in-service
  years inside the planning horizon: the solved year's generation, operating
  cost and fixed O&M held at that level, scaled by the unit's capacity
  degradation (and its fuel cost by the fuel's yearly price growth: the
  primary-energy fuel's `price_growth_rate`, a stochastic scenario's
  `fuel_price_growth`), with no life extension, so it pays its
  decommissioning in the first year past its `life_time`, all discounted
  from the current year. It is an approximation (the later years are not
  dispatched). Perfect-foresight runs are unchanged. Julia:
  `calculate_unit_npv`, `unit_npvs`, `get_units_with_negative_npv` and
  `solve_with_npv_iteration` take `extra_years`; `UnitOperation` keeps each
  unit's fuel cost and its growth.

- **Reserves are held per system, not per node.** The static and dynamic
  reserve requirement of each node (`nodes.reserve_static` /
  `reserve_dynamic`, or `reserve_static_default_ratio` × its demand) used to
  be covered only by the reservable units and batteries at that node, so a
  node with demand and no unit of its own was always short: one case paid
  2.6 TWh of reserve shortfall (260 M$) and showed distorted prices while
  the system had GWs of free capacity. The requirements of all the nodes of
  a system are now held in the pooled headroom of every reservable unit and
  battery of that system; in a merged multi-system run each original system
  keeps its own requirement, covered only by its own units (development-zone
  nodes belong to the system of the bus they connect to). The dispatch, the
  master problem and the Benders subproblems use the same constraint. The
  per-node results keep their shape: `reserve_static` / `reserve_dynamic`
  are each node's requirement held somewhere in its system, and a system
  shortfall (`loss_of_reserve_*`) is split over its nodes in proportion to
  their requirement. Every run with reserves can change: less reserve
  shortfall and lower reserve cost wherever some nodes had spare capacity
  and others did not. Constraint names: `reserve_headroom_s{k}_t{t}` and
  `reserve_dynamic_avail_s{k}_t{t}` (system `k`), and
  `reserve_static_held_*` / `reserve_dynamic_held_*` per node replace the
  `*_ub_*` bounds.

- **The RE target applies only to development runs.**
  `target_re_penetration` is a planning target: the dispatch of a
  `development` run gets that year's value on the master's RE path (capped
  at what the installed capacity can deliver), and `economic_dispatch` and
  `unit_commitment` runs apply no RE-penetration constraint. Without a
  master the dispatch used to fall back to the end-of-horizon target, so the
  first year was held to it (one case: 557 M$ of `fre_penetration_cost` in
  one year of economic dispatch); a development year whose path value was 0
  got the final target the same way. RE penetration is still computed and
  reported in every mode.

- **Out-of-range `min_power` and ramps are clamped on load.** A generator's
  `min_power` (a fraction of rated power) outside 0–1 is clamped to 0–1, and
  a negative `ramp_up`/`ramp_down` to 0 (no limit), with one warning per
  unit and field naming the nodes and values changed. They were accepted
  as they were: a `min_power` of 1.6 asked a committed unit for 160 % of its
  rating. The file still loads, so a project holding such values opens in
  the Studio, whose validation now reports `min_power` outside 0–1 and
  negative ramps as errors (it compared `min_power` with the rated power in
  MW, a check that never fired for a fraction).

- **A line's capacity and impedance are those of the whole line.**
  `capacity_mw`, `reactance_pu`, `resistance_pu` and `susceptance_pu` of a
  transmission line now describe all of its `num_circuits` circuits together,
  everywhere: the dispatch (DC and AC power flow, ACOPF, preventive N-1 and
  SCOPF), the master's node links and the Studio. `num_circuits` is
  descriptive; the model no longer multiplies the capacity by it or divides
  the impedances by it. Only a reactance derived from `reactance_per_km`
  (the value of one circuit) is divided over the circuits. A line of two
  300 MW circuits of 0.1 p.u. each is written `capacity_mw: 600`,
  `reactance_pu: 0.05`, `num_circuits: 2`, which is what the Grid Builder
  and the Studio's parallel-line merges already wrote. A hand-written YAML
  that gave the rating of one circuit with `num_circuits` > 1 must now give
  the whole line's.

- **N-1 generation security is per system in a multi-system run.** Like the
  reserves, each original system of a merged run now has its own N-1
  requirement: its own largest unit (or its own demand with
  `generation_reserve_type: percentage`), covered only by its own units' and
  batteries' headroom (`n1_gen_reserve_system_s{k}_t{t}`, likewise for the
  SCOPF and corrective forms). There used to be one requirement over the
  merged network: the largest unit of all systems, covered by the headroom
  of every system. A single-system run is unchanged. The N-1 generation dual
  reported per step is the sum over the systems.

- **A system's nominal frequency follows its buses.** When the Studio saves
  a system whose `frequency_nominal` is a frequency none of its AC buses
  runs at, it writes their most common frequency and moves
  `frequency_nadir_limit` by the same amount (49 Hz on 50 Hz becomes 59 Hz
  on 60 Hz). A Grid Builder network of a 60 Hz region used to keep the
  50 Hz / 49 Hz defaults. A mixed 50/60 Hz system keeps a nominal frequency
  some of its buses run at; `rocof_limit` (Hz/s) is not changed.

- **A new bus takes the frequency of its node.** A bus added in the editor
  or by auto-complete (the LV bus behind an auto transformer) now runs at
  the frequency of the node's other AC buses instead of 50 Hz.

- **`gen_status` and `gen_startup` in the results hold units.** They hold
  the units online and the units started (0/1 for single-unit plants, as
  before), and each dataset records the generator's `num_units` per node.
  At node level `gen_status` is now the sum over the node's buses (it was
  the maximum), so a master-built plant spread over several buses of a node
  reports all its units online. The dashboard and financial-analysis
  fallbacks charge each unit start `start_up_cost / num_units`, and the
  Commitment Heatmap shows the share of a plant's units online, with the
  units in the tooltip.

- **One rule decides which units are committed: variable renewables are not,
  everything else is.** A *variable renewable* is a `Renewable` unit whose
  fuel is sun (`Sun`, `Solar`, `PV`), wind, an ocean resource (`OTEC`,
  `Wave`, `Tidal`) or none (`None`, empty), or water / hydro at a node where
  it has no reservoir. It has no on/off status or start-ups in unit
  commitment, holds no reserve, is left out of the generation N-1 headroom
  and is what curtailment measures. Every other unit is dispatchable,
  renewable or not: biomass, biogas, geothermal, waste and reservoir hydro
  are now committed like thermal units (minimum output, start-up cost,
  minimum up/down times), hold static and dynamic reserve when `reservable`
  (reservoir hydro held none before), count in the N-1 headroom, take part
  in the master's LP start-ups and are PV buses in the AC power flow. A
  candidate technology follows the same rule in the master's reserves and
  curtailment. The renewable-energy share still counts every `Renewable`
  unit. Before, the exemption was keyed on `type == "Renewable"`, so a
  biomass plant with a minimum output and a start-up cost was never
  committed (status 0 while it generated) and its unused capacity was
  counted, and priced, as curtailment.

- **Capacity adequacy counts dispatchable units at their availability.** In
  the master problem's capacity adequacy constraint (`reserve_margin`), every
  non-`Renewable` unit and all storage counted at full capacity whatever its
  availability profile, and `Renewable` units that can be dispatched
  (biomass, reservoir hydro) counted at the minimum of their profile, which
  is 0 for a seasonal sugar mill. All units now follow one rule. Variable
  renewables (sun, wind, ocean, run-of-river hydro) keep their capacity
  credit, the minimum of their profile. Every other generator, technology,
  battery and battery technology counts at its mean availability over the
  node's peak period, the year's top 10 % demand steps, so derates, outages
  and seasons in the profile count. A unit without a profile still counts
  fully. The monolithic, Benders and stochastic masters share the
  constraint. Plans whose dispatchable units have availability profiles may
  now build more firm capacity.

- **Large masters no longer stall interior-point solvers.** In the master
  problem, every technology, battery-technology, transmission, reservoir,
  converter and fuel build was written, with its degradation, into each
  hourly constraint of every later year: output and reserve limits,
  curtailment, battery, line, reservoir, converter and fuel limits. On a
  long, many-node horizon these investment columns were dense. A 25-year
  master had about 13,000 of them, and Gurobi's barrier needed ~40 GB per
  factorisation and ~200 s per iteration, so the solve could not finish.
  Each year's built capacity is now one variable, defined once from the
  investments, and the hourly constraints use that variable. The LP and its
  optimum are unchanged: same objective, same investments, same results. An
  investment column now has a few nonzeros whatever the number of hours. The
  Benders master, which has no hourly rows, is unchanged. See Capacity
  Expansion §6.5 (capacity state variables) in the docs.

- **The master pays for investment as annuities.** A MW (or MWh) built used
  to cost its full overnight cost in the build year, with no residual value
  at the end of the horizon. Capacity built in the last years of a run then
  carried its whole cost for a few years of service and was seldom built.
  Each build now pays `CRF(r, L)` × its overnight cost in every year it is in
  service inside the horizon, discounted like that year's other costs (as
  GenX and PyPSA do). Here `CRF(r, L) = r(1+r)^L / ((1+r)^L − 1)`, `r` is the
  discount rate (a stochastic scenario's own), and `L` is the build's
  lifetime: the technology or battery technology `lifetime`, the converter's
  and electrolyzer's `life_time`, the generator's `life_time` for reservoir
  capacity, the fuel infrastructure's storage and transport `lifetime`, and
  40 years for transmission, which has no lifetime field. This applies in
  every master mode (monolithic, TSAM, stochastic, myopic, MGA/SPORES and
  Benders). A plan from the same configuration can change: more capacity
  built late in the horizon, especially renewables and storage. The annual
  budget (`MAX_ANNUAL_SYSTEM_COST`) still limits the overnight cost
  committed in each year.

- **The master's RE target is annual, with one shortfall per system and
  year.** The target used to be held on every representative day, so a
  sunny day's renewable surplus could not make up for a cloudy day. A second,
  yearly ratio constraint had a slack shared by all systems, a fraction
  priced at a generic 1 M$ per 100 % shortfall; it was redundant with the
  daily constraints and never bound. Now each system's renewable energy over
  the year (its representative days or TSAM periods scaled to the year) plus
  the energy missing must cover the target share of its demand. Each MWh
  missing costs
  `penalties.fre_penetration_loss` (the dispatch's penalty, 100 $/MWh by
  default and when it is 0 or less; × `penalty_fre_penetration` in a
  stochastic scenario), the price the daily shortfall already had. The cost
  is added to the year's operating cost and discounted like it. Each system
  of a merged run has its own target and shortfall, and so does each
  stochastic scenario. Benders shares each year's target out over its
  representative days and reaches the same optimum.
  `re_penetration_by_year` / `re_penetration_by_system` now report the
  achieved share (renewable energy over demand).

- **The investment budget and capacity adequacy bind.** Their slacks shared
  the RE target's generic penalty of 1 M$ per unit. Going over the budget
  therefore cost 1 $ per $, so the budget had no effect. Each $ over the
  budget now costs 10 $. Each MW of adequacy shortfall at a node now costs
  `penalties.loss_of_load` × the hours of the node's peak period (the top
  10 % of the year's demand), which is more than any firm capacity.
  Neither slack makes the master infeasible. Both are discounted like the
  year's other costs.

- **Removed `slack_penalty`** from `MasterProblemAdapter` and the Julia
  `MasterProblemInput`, because the master no longer uses it.

- **A myopic run stops when a year's master is not optimal.** The run used
  to log "not optimal" and go on: the later years planned from a fleet
  without that year's builds, and the dispatch ran on the stale plan. It now
  stops with an error that names the year, the solver status and the years
  already planned, and, for an infeasible master, the constraints that
  cannot hold together (when the solver can compute them; HiGHS and Gurobi
  can).
  Like a perfect-foresight master that fails, no dispatch is run.

- `re_penetration_ratio` in the master is now the actual RE share
  (renewable energy used over demand; the probability-weighted energy over
  the weighted demand in a stochastic master), with no upper bound. The
  minimum-increment floor joins the RE target row (`re_target_s*_y*`
  requires the higher of the two); `add_re_increment_constraints!` is
  replaced by `add_re_growth_cap!` and `define_re_share!`, and
  `MasterProblemInput` takes `re_share_anchor` (the share before year 1;
  the myopic runner passes last year's achieved share). A minimum
  increment above the maximum no longer makes the master infeasible.

- **A master problem stopped at a limit with a feasible plan is used.** A
  master that reached `solver.time_limit` (or an iteration, node or other
  limit) was a failure even when the solver held a feasible plan, and the
  run aborted; the dispatch already accepted such a solution. The
  perfect-foresight, myopic, stochastic and NPV-retirement masters now use
  it with a WARNING giving the objective, the solver's bound and the gap,
  and a Benders master iteration stopped that way is evaluated and cut
  (its lower bound is a proven one or the previous iteration's). A limit
  without a feasible plan is still a failure, now with an error that
  suggests raising `solver.time_limit` or using barrier without crossover.

- **Julia log messages reach the ESFEX console and log file.** Under
  juliacall the Julia models' `@info` / `@warn` / `@error` lines went to the
  bare process stderr, outside Python logging: Benders iterations (lower and
  upper bound, gap), warm-start progress and Julia warnings never appeared
  in the run's log file, and a long Benders run showed no progress at all.
  ESFEX now installs a Julia logger (`ESFEX.set_log_callback`) that hands
  every record to the `esfex.julia` Python logger at its level (DEBUG, INFO,
  WARNING, ERROR), with its key = value pairs and honouring `maxlog`. Benders
  progress lines are milestones, so the `basic` console shows them too; other
  Julia INFO lines appear from `verbose` on, and everything is in the log
  file. Debug records are forwarded only from ESFEX's own code, not from Base
  or the packages it loads. Records logged on worker threads are sent with
  the next record of the main thread.

- **The master's representative days are chosen once, for every year.** Each
  planning year used to pick its own peak-demand days, so the weather sample
  changed from year to year and the share the existing renewables gave swung
  with no capacity change (one myopic run: 49 → 59 → 54 → 67 %), pushing
  some years over the RE growth cap. The days are now chosen once, on the
  horizon means, the mean over the planning years of each hour of the year
  (how they are chosen: see the next entry). Every year models the same
  calendar days with its own demand and its own block of multi-year
  profiles; day weights are unchanged. This holds in the perfect-foresight,
  stochastic, MGA and Benders masters and in every annual master of a myopic
  run. The log lists the dates ("Representative days, the same for every
  planning year: …"). `MasterProblemInput` has a new field `rep_day_offsets`
  (the days as steps within a year; the runner passes them, a master built
  without them chooses them the same way), and `MasterProblemAdapter` the
  matching `rep_day_offsets` argument. With `use_tsam: true` the TSAM
  periods are also clustered once, on the horizon-mean demand and renewable
  availability, and every year (every myopic annual master) uses the same
  periods and weights.

- **The default representative days match the year's demand and renewable
  energy.** The master's days were the peak-demand day plus the highest-peak
  day of each segment of the year, chosen from the demand alone. Every day
  stands for 365 / `representative_days` days, so where hot days are also
  sunny and windy the master saw a year with far more demand, sun and wind
  than the real one. In one case with 5 days it saw 6 % more demand, 14 %
  more sun and 45 % more wind. It reported 95 % RE in 2040 where the hourly
  dispatch of the same plan gave 65 %, and retired thermal plants the real
  year needed (up to 815 GWh/yr of load shed in the dispatch). The
  peak-demand day is still always selected and the year is still split into
  `representative_days` segments with one day each, `min_day_separation`
  apart. The other days are now chosen so that, for the system demand and
  for each distinct availability profile of the renewable generators and the
  renewable candidate technologies, the mean over the days matches the
  annual mean (horizon means, as before; least squares of the relative
  errors). That case with 5 days: demand × 1.002, PV × 1.000, wind × 1.007,
  hydro × 1.002. The days stay the same for every planning year, day weights
  are unchanged, and the monolithic, stochastic, MGA, Benders and myopic
  masters all use them. The log now lists, for the demand and each renewable
  profile, the mean on the days over the annual mean ("Representative days
  mean / annual mean: demand 1.002, …"), and warns when one is off by more
  than 10 % (with few days a strongly seasonal profile cannot be matched: a
  sugar-mill biomass profile, zero for 8 months, is on 2 of the 5 days, ×
  1.22). A master built in Julia without `rep_day_offsets` chooses its days
  the same way from its renewable generators' and technologies'
  availability. New Julia functions `select_matching_days`,
  `representative_day_ratios` (and `representative_day_offsets` takes
  `profiles`); new bridge function `master_rep_day_ratios` (and
  `master_rep_day_offsets` takes `profiles`). `select_representative_days`
  (the old peak-based rule) is kept but no longer used by default.

- **TSAM also clusters the candidate technologies' availability.** With
  `use_tsam: true` the periods were clustered on the demand and the
  existing renewable generators' availability only. The renewable candidate
  technologies' profiles, which are what the master builds, are now
  included, and units that share a profile count it once. The log lists the
  weighted mean of each profile on the periods over its annual mean.

- **One RE-share definition everywhere: renewable over total generation.**
  The RE share (RE penetration) is now the renewable generation over the
  total generation, energy-weighted over the year, in the RE target and its
  bounds, every master (perfect foresight, stochastic, MGA, Benders, each
  year of a myopic run), the myopic anchors and growth caps, the dispatch's
  RE target and results, the run log, the HDF5 `renewable_penetration` and
  the dashboard. "Renewable" is one rule: a generator or technology of type
  `Renewable`; battery discharge is neither renewable nor generation. The
  share never passes 100 %, and 100 % means no fossil generation. Before,
  the master measured renewable energy used over demand (one run reported
  102–105 % while fossil units still ran, and load shed counted against the
  share), the dispatch target asked for renewable energy ≥ target × demand,
  and the year's dispatch share was the plain mean of its rolling windows'
  shares, however much each window generated.
  - The target is linear: renewable generation + shortfall ≥ target × total
    generation. The growth cap (`max_annual_increment`) is exact in year 1
    and in every myopic year (renewable ≤ (last share + increment) × total
    generation); from the second year of a multi-year master on it takes
    generation to grow like demand from one year to the next, which keeps
    the model linear (exact when losses and load shed are the same share of
    demand in both years).
  - The master variable that links one year's renewable generation to the
    next year's cap is renamed `re_energy_ratio` (renewable generation over
    demand; it was `re_penetration_ratio`, documented as the share), the
    Benders copy key `(:re_energy, s, y)`.
  - The initial share estimate counts the renewables' scheduled outages.
  - Each `generation/` dataset of the HDF5 now carries `is_renewable`. The
    dashboard computes its RE share from it (older files fall back to the
    technology labels, which no longer count nuclear as renewable) and no
    longer counts battery discharge or load shed as generation in the unit
    commitment view; the results panel's renewable flags read the stored
    generator type (they were always false).

- **The curtailment limit is annual, per system.** `max_curtailment_ratio`
  held on every representative day of the master, over all systems together:
  a year far below its limit was infeasible when one of its days curtailed
  more (a Benders run: a year curtailing 226.7 GWh against a 580.8 GWh limit
  was rejected because one of its five days curtailed more than 5 %, and the
  upper bound stopped improving for four iterations). Now each system's
  curtailment over the year, its representative days or TSAM periods
  weighted to the year as their cost is, is at most `max_curtailment_ratio`
  × its renewable generation over the year (`max_curtailment_s{σ}_y{y}`);
  single days may curtail more. This holds in every master: monolithic (one
  or many years), TSAM, stochastic (each scenario its own), MGA and the
  myopic years, and in Benders (the year subproblems, the master's operating
  bound, the feasibility cuts and the log's "Years: n of N within the
  curtailment limit", whose report now reads "breaks the annual curtailment
  limit"). Curtailing existing renewables down to the RE growth cap stays
  exempt, now as one annual allowance per system. The dispatch is unchanged:
  it prices curtailment at `curtailment_cost`.

- **`esfex train-demand-model` matches what training does.** Its
  `--cache-dir`, `--countries`, `--year-start` and `--year-end` options were
  passed to the training and silently ignored, and its help described a
  World Bank download that no longer happens. The command now trains on the
  dataset of `esfex build-demand-dataset`: `--cache-dir` is that dataset's
  directory, and the new `--engine` (`xgboost` or `tft`) and `--folds`
  (temporal cross-validation folds) options reach the training;
  `--countries`, `--year-start` and `--year-end` are gone. `--output` is now
  also honoured by the TFT engine, which wrote to its default path whatever
  was given. In Python, `train_demand_model` raises `TypeError` for a
  keyword it does not use instead of ignoring it.

- **The Grid Builder's demand forecast uses the final model of the demand
  article.** The density model shipped so far (`demand_density_hourly_xgb`)
  was the design of the article's first submission: 18 predictors, trained
  on series whose clocks had not been checked. It is replaced by the model
  of the revision (`demand_density_v2`, specification
  `level_geo_two_shallow`), fitted on 9.0 million hours of 166 series in 83
  countries, every series audited onto UTC. It adds the long-run climate of
  the place (mean and 5-95 % spread of its daily mean temperature), how
  electricity is used there (electric share of household energy, share of
  electricity used in buildings; by state in the USA and by province in
  Canada), local solar time and the month shifted by half a year in the
  southern hemisphere, and it is trained in two rounds (a shallow model of
  the level of each place, then the hourly model starting from it). On the
  article's cross-validation it explains hourly demand density in withheld
  countries with R² 0.83 (0.79 for the first design) and in withheld
  regions with R² 0.72 (0.60); its sensitivity to temperature tracks the
  observed one with r 0.86 in withheld countries (0.76). ESFEX builds every
  predictor as the article's training table does; on 1.15 million hours of
  that table its predictions are identical to the article's.
- **The density model works on UTC hours.** Its hour of the day and month
  are UTC, its weekday and holidays those of the local date, and the
  temperature of each hour that instant's: ERA5 is read in UTC, and the
  CMIP6 curve, built on each node's local time, is moved to UTC. Each
  node's forecast is then put on its local civil time, as before, and the
  saved demand on the model clock. Where the zone has daylight saving time,
  the autumn hour that local time repeats reads the hour before it.
- **Density per km² of land, from each cell's population.** The forecast
  sampled the population density of one 30-arc-second pixel at the centre
  of each 0.25° cell, divided the cell's GDP by its whole area and
  multiplied the predicted density by the whole area, sea included. It now
  uses each cell's population (WorldPop 2020, summed per cell) and land
  area, as the model was trained and as the article maps it: population and
  GDP per km² of land, density times land area, and a cell needs people,
  land and GDP to get demand. Population, land, climate normals and
  electricity-use context of every cell ship with the model (about 3 MB);
  the GPW population tiles are no longer downloaded for the forecast.
- **Effect on a case of 136 nodes** (base year 2025, SSP2, same temperature
  for both models): with the case's CMIP6 climate the yearly demand goes
  from 21.4 to 21.7 TWh and the peak from 3,249 to 3,219 MW; with the ERA5
  weather year, from 20.9 to 20.5 TWh and from 3,292 to 3,175 MW. The daily
  peak moves from 17:00 to 18:00 local time (to 21:00 on most days with
  CMIP6), the evening is above midday (it was level), the yearly peak moves
  from 14:00 to 16:00 (ERA5) or 21:00 (CMIP6), and the mean day is closer to
  the country's observed load of 2015-2019 (correlation 0.89 against 0.82
  with ERA5), whose evening peak is at 18:00. A demand made by the earlier
  model is not changed; forecast it again to use the new one.

- **The master's annual curtailment limit is priced above the cap.**
  `max_curtailment_ratio` was a hard constraint in every master (monolithic,
  TSAM, stochastic, MGA, myopic). When existing renewables had to curtail
  more than it allows, the master was infeasible; with line losses, the loss
  repair then kept the PWL solution, whose lines lose more than the PWL loss
  of their flows. Curtailment above the limit is now a slack
  (`curtailment_excess_s{σ}_y{y}`, MWh/yr) priced at 10⁴ $/MWh
  (`CURTAILMENT_EXCESS_PENALTY`), an operating cost of the year, and a
  WARNING names each system and year that curtails above its limit, with the
  excess in GWh/yr and its renewable generation. When the limit can be met
  the plan and the objective are unchanged. MGA and SPORES alternatives may
  not curtail above the limit more than the cost-optimal plan does, so the
  cost slack cannot buy curtailment. NPV-based retirement undoes a round
  whose re-solve curtails more above the limit than the plan before (as it
  undid the then infeasible re-solve: retiring the store that held the
  limit). Benders keeps the hard limit.

- **Dispatch windows are solved like the master.** A Gurobi dispatch solve
  that ends `NUMERICAL_ERROR` or `SUBOPTIMAL` (`LOCALLY_SOLVED`) is solved
  once more with the homogeneous barrier (`BarHomogeneous = 1`), each solve
  of the line-loss repair too, and a repair round whose re-solve is still
  not optimal is undone (the round before solved again), as the master does
  since round 37 (`ESFEX.optimize_dispatch!`). The dispatch used to accept a
  suboptimal point silently and repair its losses from it. A window still
  `LOCALLY_SOLVED` after the retry keeps its feasible point with a WARNING
  that names the window, its year and first hour (Ipopt's `LOCALLY_SOLVED`
  on the AC models stays silent); one still `LOCALLY_SOLVED` without a
  feasible point is now a failed window.

- **`max_annual_system_cost` is now `max_annual_investment`, and the
  dispatch no longer uses it.** The key had two meanings: the master's cap on
  each build year's overnight investment, and, prorated to each dispatch
  window by its hours, a soft cap on the window's fuel, maintenance and fixed
  O&M. With its fleet fixed, the dispatch could not meet it and paid a
  penalty (10 × the largest variable cost per $) instead of representing any
  real scarcity, so the budget was counted twice. The key is now
  `max_annual_investment` and caps only the master's investment, as before;
  the dispatch has its own optional operating budget (above). Files with
  `max_annual_system_cost` or `MAX_ANNUAL_SYSTEM_COST` still load: the old
  key is read as `max_annual_investment` (one info line), it is not reported
  as unknown, and the Studio saves it under the new name. A run that relied
  on the old dispatch cap now dispatches without it; set
  `max_annual_operating_cost` for an operating budget.


- **Studio runs write their results into the project's folder.** A run
  started from the Studio wrote to `results` relative to the directory the
  Studio was launched from, so a project opened from another directory (or in
  another session) found no results. Runs now write to `results` next to the
  saved configuration; a project that was never saved writes to
  `~/.cache/esfex/studio_results`, and the status bar says where when the run
  starts. `esfex run` keeps its default (`./results` relative to the current
  directory).

### Fixed

- **The wind workflows run with windrex from PyPI.** The Wind wizard, its
  advanced steps and the availability generator's turbine list imported
  names that windrex 0.1.1 does not export at the top of the package, so
  they stopped with an `ImportError`. They import them from their modules.

- **The demand model gets its holidays.** `holidays` was used but not a
  dependency: without it every day was a working day. It is now a
  dependency, pinned to 0.94, the release the model's training table was
  built with (0.109 moves India's holidays).

- **The Marginal Technology chart says what its colours mean.** A legend
  names the technology of each colour, and each panel has a title. The
  hourly strip was painted with Plotly's default colours instead of the
  technology colours. Gas and hydrogen now have their own palette colours
  instead of the grey of "Other" in the UC charts.

- **MGA and SPORES run with a curtailment limit.** With
  `max_curtailment_ratio` below 1 and two or more systems or years with
  renewables, MGA and SPORES stopped with `OptimizeNotCalled` right after the
  cost-optimal plan: holding the first curtailment excess changed the model,
  which discarded the solution the next one was read from.

- **The master counts the transformers between nodes.** A node link took its
  capacity and impedance from the lines between the two nodes only. A pair
  of nodes joined by a 220/110 kV transformer and a 110 kV line got the
  line's capacity alone (1,200 MW instead of 4,200 MW in one case), so the
  master planned with a weaker network than the dispatch runs. This affects
  every case whose node boundaries cross a transformer, at any
  simplification level.

- **The single-line diagram draws the transformers between nodes.** It left
  out every transformer whose two ends sit in different nodes, which cut the
  drawn network wherever a node boundary crosses a substation (one reduced
  case lost 10 of its 38 transformers). They are drawn as links between the
  two blocks.

- **The single-line diagram's legend shows a neutral line.** The
  Transmission Line sample took the colour of the first line drawn (red
  where that line joins buses of different voltages); lines take the colour
  of their voltage, given under Voltage Levels. Lines between buses of
  different voltages, drawn red and dashed, have their own legend row.

- **The Grid Builder gives a transformer to every voltage a station's lines
  run at.** A line end snaps to a bus of its own voltage or to an untagged
  one, so an untagged substation collected its 220 and 110 kV lines on one
  bus, and a chain of untagged buses between a 220 kV and a 110 kV line
  ended on a bus with both. The bus took the highest voltage and the other
  lines joined two voltages with no transformer. Each other voltage now gets
  a bus at the same place and the substation's transformer; the build report
  lists them.

- **The level-2 reduction draws no line between two voltages.** A voltage
  that only lines between buses of different voltages reach (a mistagged
  bus, a generator terminal wired to its bus by a line) no longer makes a
  level, and a level the data leaves unconnected joins the main level of the
  nearest voltage, the main levels being those on the largest connected
  network. A stray 500 kV fragment of a few buses had absorbed a node's
  whole 275–77 kV network.

- **The Grid Builder's Min voltage takes decimals.** It was a whole-number
  field, so a floor at a standard level such as 13.8 or 34.5 kV could not
  be entered.

- **Apply Demand & Fractions runs in the background.** Writing every
  node's multi-year demand (about 45 s for 136 nodes and 25 years) ran on
  the interface thread: the Grid Builder froze, with no sign of progress,
  while the bar followed only the quick distribution. It runs on a worker
  thread with its own progress bar; Back and Close wait for it and Cancel
  stops it. Its result message is translated.

- **A year of dispatch with primary energy no longer runs out of memory.**
  Each rolling-horizon window added the primary-energy cost to the objective
  with code run at the top level of Julia's `Main`, where the objective and
  the temporaries of `@objective` became globals, new ones every window,
  each holding its window's model. On one case memory grew by 0.5 GB a
  window and the process was killed at window 172 of 209 (102 GB); it now
  stays at about 7 GB.

- **Fuel is not lost on its way into a tank unless a loss is given.** With
  primary energy on, every unit bought at a node or shipped to it enters
  the node's tank, at the tank's `efficiency`. A fuel with no
  `fuel_infrastructure` entry took 0.8: a fifth of all its fuel was lost,
  even at nodes without a tank, and every MWh it made cost 25 % more than
  without primary energy. The default is now 1 (no loss).

- **A unit's fuel cost is the one configured.** Without primary energy, when
  the Studio layout held the positions of the units and fuel storages, every
  thermal unit's `fuel_cost` was raised by the transport from the nearest
  storage, at 0.5 $ per fuel unit and km whatever the unit (tonne or MMBTU),
  and with the efficiency averaged over every node (see above). It was
  logged only at debug level. On one case some gas units came out at 20,000
  to 61,000 $/MWh instead of 27 to 44, so they never ran. The adjustment is
  removed: `fuel_cost` (or the one the fuels block gives) is used as it is,
  and fuel transport is modelled by primary energy, with its routes.

- **Fuel-coupled units burn the fuel their efficiency says.** The MWh a unit
  makes from a unit of fuel was `energy_content` × the mean of its
  `eff_at_rated` over every node of the system, counting the nodes where the
  unit has no capacity (efficiency 0). A plant at one of the 136 nodes of a
  case came out 135 times less efficient (0.0023 instead of 0.31) and burnt
  135 times its fuel: with primary energy on, the dispatch and the master
  ran short of fuel and shed load. The efficiency is now the unit's at its
  nodes, weighted by rated power.

- **A fuel shortfall is never cheaper than the fuel.** With primary energy
  on, the fuel a unit burns is covered by what its node's tank releases plus
  a shortfall, priced at `penalties.loss_of_fuel_supply` (default 100
  $/unit). Below the fuel's price (775 $/t for diesel in one case) the
  shortfall was a cheaper fuel: units ran on it instead of buying fuel, in
  the dispatch and in the master, which then planned on fuel that does not
  exist (on that case the master's 2026 cost fell from 1,960 to 1,013 M$ and
  2025 built 380 MW more engines). A shortfall now costs
  `loss_of_fuel_supply` or ten times the fuel's price in the year plus its
  largest import cost, whichever is higher (`fuel_shortage_penalty`). The
  warning that asked to raise the penalty is gone.

- **One Spanish term per concept.** The same concept had several names
  across the Studio. Now curtailment and spillage are "vertimiento" (it was
  also "curtailment", "derrame" and "vertido"), load shedding and the loss-of-
  load cost are "deslastre de carga" (also "pérdida de carga" and
  "deslastre"), and $B is "miles de M$" everywhere ("mil M$" in two charts).
  The reliability indices keep their standard names (LOLP, LOLH, LOLF, VOLL,
  ENS). Converters are "AC/DC" in every language (Spanish, French and
  Portuguese mixed it with "CA/CC"). The French and Japanese $B labels are
  made uniform too.
  `tests/test_i18n_glossary.py` keeps the glossary.

- **The wind wizard reaches its analysis step again.** Leaving the criteria
  step raised a TypeError, so no wind analysis could start: the step built
  windrex's MCDA settings, whose criteria have no `direction` and which keep
  no LULC scores, while the wizard runs esfex's own wind analyzer. It now
  builds esfex's settings, as the turbine step already did for `WindConfig`.
  The solar PV wizard was not affected.

- **Open views follow a language change.** Some texts built in Python kept
  the old language until the view was rebuilt. Now:
  - the dashboard fetches its data again, so its series and cost components
    change too;
  - the results viewer relabels its chart list and toolbar and redraws its
    charts (a hidden viewer does it when it is shown again);
  - the MGA charts' labels and hover texts are cached per language, not
    once per file;
  - the single-line diagram relabels its loads in place, and the N-1 entries
    and badge are rebuilt for the selected contingency.

  The Grid Builder's node-placement criteria, its clustering progress and
  the availability profiles' weather progress were also still English; they
  are translated now, and the multi-hazard screening has a name in every
  language.

- **Risk workbench texts are current.** The fragility library editor said
  "49 built-in curves from NHESS-2024 and PNNL-33587"; the library has 170
  curves from several more sources. The count and the main sources are now
  read from the library. The two warnings for missing node coordinates sent
  the user to a "Site & Screening" tab that no longer exists; they now say
  that the system's nodes and elements have no location and how to give them
  one.

- **MGA charts show their empty-state messages.** Nine MGA result pages
  (composition, pathway, parallel coordinates, dendrogram, decision factors,
  similarity, projection, spatial, robustness frontier) wrote "no data"-type
  messages from their drawing code and then hid the status line as soon as
  drawing returned, so an empty chart showed nothing. The status line is now
  hidden before drawing.

- **Texts built in Python are translated too.** Labels the Studio's Python
  code builds stayed English in every language. They are now translated
  (about 660 new keys):
  - the result charts' data (month names, cash-flow components, Sankey
    nodes, MGA objectives and axes, unit-commitment buckets, system metrics,
    error messages);
  - the dashboard's series and cost components, the map's risk and results
    legends, the single-line diagram's load labels and N-1 descriptions;
  - the financial charts and the wind and solar analysis progress;
  - the validation messages, with their categories and actions in the
    validation dialog;
  - the Grid Builder's build report, warnings, voltage decisions and
    progress.

  English text is word for word what it was. Messages from core modules
  that the CLI and agents also use (hazard and sensitivity progress) stay
  English. `tr()` now returns English before any language is set, so Studio
  modules used outside the Studio read English, not raw keys. Spanish uses
  "tensión" for voltage throughout.

- **The map, single-line diagram, dashboard and result charts are
  translated.** These web views showed English in every language. Their text
  now comes from the `web` section of the translation files (about 570 new
  keys): map popups, drawing hints and the Leaflet.draw tooltips; the SLD
  legend, tooltips, symbols and results overlays; the dashboard's cards, KPIs
  and year detail; the interruptions editor; and the titles, axes, legends and
  hover texts of the 36 result chart pages. Month names follow the language.
  The map, SLD, dashboard and interruptions editor relabel themselves when
  the language changes; an open result chart takes the new language on its
  next refresh. Labels that the Python side still sends in English inside the
  chart data (cash-flow components, Sankey nodes, error messages) are not
  covered yet.

- **The whole Studio is translated.** About 760 texts outside the Grid
  Builder were written in English in the code, so they stayed English in
  every language: the main window (console, SLD bar, dialogs, status bar),
  the risk workbench, the financial wizard, the OTEC Studio, the wind, solar,
  EV and demand wizards, and the element forms, panels and dialogs (around
  1,340 new keys in each of the five languages). Combo boxes that showed
  internal values (`straight_line`, `onshore`, `circle`, `ac`, `cvar`, ...)
  now show translated names; the model still receives the same values.
  Spanish now says costo, VPN and usted throughout, and Portuguese VAL.
  Charts draw Japanese text: a CJK font installed on the system backs up
  matplotlib's default font (`esfex.visualization.plot_fonts`). A test opens
  the main windows and forms in Spanish and Japanese and fails on any raw
  translation key on screen.

- **The Grid Builder is translated.** About 60 of its texts were written in
  English in the code (the step tabs, the Back/Next/Cancel buttons, the
  filter labels, every table header, the warnings and the status messages),
  so they stayed English in every language. The fetch summary also listed the
  feature types by their internal names (`fuel_entry(s)`). All are now
  translated in the five languages.

- **No raw translation keys in the Studio.** Sixteen texts showed their key
  instead of a translation, in every language: the advanced Solar PV
  wizard's resource and financial results (`wizard_solar_pv.lcoe`, `.npv`,
  `.irr`, `.mean_ghi`, ...), the invalid-line message, the reservoir inflow
  file hint, the multi-electrolyzer header, the results charts' day count and
  the fuel-route action in Preferences. They now have translations in all
  five languages, and a test checks that every key the Studio uses exists and
  that no new untranslated text is added (the texts still hard-coded in
  English are listed in `tests/i18n_untranslated_baseline.json`).

- **The Grid Builder's steps fit the wizard.** Step 1 laid out its four data
  sources in one row and its settings in four columns, and steps 1 and 2 had
  unwrapped intro text, so a step's page was wider than the wizard (step 1:
  834 px in Spanish, step 2: 1245 px in English) and scrolled sideways, with
  the build progress bar running past the window's edge. The sources and
  settings now take two columns and the texts wrap.

- **OSM voltage tags with units are read.** The Grid Builder read only plain
  numbers in the `voltage` tag, so `110 kV`, `13.8kV`, `220/110 kV`,
  `220000/110000` or `2x220000` counted as untagged. It now accepts units
  (applied to a whole list), the `/` separator, a decimal comma before `kV`,
  circuit prefixes and repeated levels, as PyPSA-Eur and PyPSA-Earth do.
  Words such as `medium` stay unknown, for the builder to infer.

- **Clicking a bus in the single-line diagram opens its form.** The SLD
  sent its layout key (`bus_<id>`) instead of the bus id, so the bus form
  opened empty (no system, bus ID, name or parent node), and selecting a bus
  in the element tree never highlighted its bar in the SLD.

- **Grid Builder voltages come from the data, not fixed numbers.** The OSM
  reader filled a missing `voltage` tag from the substation role
  (`transmission` 220 kV, `sub_transmission` 110 kV, `distribution` 33 kV),
  gave an untagged transformer secondary 110 kV and an untagged converter
  220 kV, and the builder set anything still unknown to 220 kV, in every
  country. In one country this made the 34.5 kV system of a small island a
  220 kV one (its equivalent line rated about 2,000 MW), and stations tagged
  132 or 138 kV, levels none of its lines carries, put 132 kV buses and
  lines into the 220/110 kV grid. Unknown voltages are now inferred from the
  lines; a bus no tagged line reaches gets the medium-voltage level the data
  tags most (else 33 kV at 50 Hz, 34.5 kV at 60 Hz), and the voltage floor
  keeps those not connected to any tagged voltage, such as an island's grid.
  Station tags are checked against the lines at 60 kV and above: a station
  whose own lines all carry another single level takes it, and a level no
  line carries is resolved against the standard nominal voltages (IEC 60038,
  ANSI C84.1): the level the station's name states, else a misplaced decimal
  for a distribution station whose corrected level is standard and used in
  the data, else the nearest line level within 30 % (a station whose name
  says 13.8 kV, tagged 138 kV, becomes 13.8 kV; another tagged 138 kV, 110
  kV). The default medium voltage is the standard level the data tags most.
  Every decision is listed in the build summary and returned as
  `ParseResult.voltage_decisions`.

- **Myopic planning remembers earlier years.** Each one-year master in
  `planning_mode: myopic` planned from the base-year fleet: the aged units
  and the capacity built in earlier years were applied to a copy of the
  configuration the master never read, and were matched by technology key
  against generator keys, so they never applied. Every year rebuilt what the
  year before had built, and the operational dispatch received none of the
  myopic investments. Each year's master now starts from the merged master
  system with its units aged by the years elapsed, holds the capacity built
  in earlier years as existing units of their technology (at the nodes where
  they were built, ageing from their build year, retired at the technology's
  lifetime), and can only build what is left of each technology's
  `invest_max_power` / `invest_max_capacity` (a limit over the whole
  horizon, as in perfect foresight). The dispatch of each year now gets that
  year's capacity, like a perfect-foresight run.

- **Reservoir inflow on the master's representative days.** Each
  representative day of the master problem (also each TSAM period and each
  Benders subproblem) read the availability profiles of its own hours, but
  the reservoir inflow from the start of the profile: every day saw the
  inflow of the first hours of the year (the first hours of the year's block
  in a myopic run). Hydro investment and dispatch in the master were planned
  on that inflow. Each day now reads the inflow of its own hours.

- **Distinct ids for fuel routes between the same systems.** The routes of
  an inter-system `fuel_route` link were named `link_<A>_<B>_<i>_fwd|rev`
  with `i` counted within the link, so two fuel links between the same
  systems (Diesel and LNG, say) produced the same route ids. The ids are now
  `link<k>_<A>_<B>_<fuel>_<i>_fwd|rev`, with `k` the link's position in
  `systems_links`.

- **`esfex studio` no longer ends in a traceback after "Save anyway".**
  When the last save wrote a configuration with errors, reloading the file
  after the window closed raised and the CLI printed a traceback. It now
  says the file was saved but does not validate, prints the error, and exits
  with code 1. `launch_studio()` raises the new
  `esfex.config.loader.SavedConfigInvalidError` (a `ConfigLoadError`, with
  the file in `path`), and the `esfex-studio` launcher closes quietly.

- **Primary-energy cost totals in $.** The `total_fuel_cost`,
  `total_transport_cost` and `total_loss_penalty` attributes of each year's
  `primary_energy` group were written in M$ (the solver's internal unit),
  while every other cost in the results file is in $ and the Studio's
  primary-energy cost charts read them as $ (showing values a million times
  too small). They are now in $; the primary-energy tutorial said M$ and is
  corrected.

- **Minimum output of units built by the master.** The dispatch's units for
  master investments stored the technology's `min_output` times the built
  MW in `min_power`, which every other unit reads as a fraction of rated
  power. With unit commitment their minimum stable output was
  `min_output × rated²` MW, so a built thermal unit with a minimum output
  could not be committed. `min_power` is now the technology's `min_output`
  per node.

- Two transmission links between the same two systems no longer share a
  line id: each link restarts its connection index, so the second one's
  lines were also named `link_<A>_<B>_0`; later ones now get a `_2`, `_3`…
  suffix.

- **Reservoir, battery-spillage, inertia, transfer-margin and N-1 results are
  kept.** The rolling-horizon window result left them out, so
  `YearResults.reservoir_level` / `reservoir_spillage` / `reservoir_pump` /
  `reservoir_invest_capacity`, `bat_spillage`, `loss_of_inertia`,
  `transfer_margin` and the N-1 duals and binding contingencies were always
  empty and their HDF5 groups (`reservoir_*`, `battery_spillage`,
  `loss_of_inertia`, `transfer_margin`, `n1_security/`) were never written.
  They are now forwarded, trimmed to each window's committed steps like the
  other series, summed from buses to nodes, and expanded back to the
  original buses under network reduction. `reservoir_level` holds the level
  at the start of each hour (`(nodes, hours)`, like `battery_soc`); the
  reservoir capacity built by the dispatch is written as
  `reservoir_invest_capacity/{name}`. `n1_security_cost` is still 0: the
  model does not compute the incremental cost of N-1 (the shortfall penalty
  is `cost_breakdown/n1_security_shortfall_cost`), which the docs now say.
- **Primary-energy results over rolling-horizon windows.** Each window's
  per-period fuel supply, non-electric demand served, fuel shortfall and
  transport flows were added element-wise to the other windows', overlap
  included, and the fuel, transport and shortfall costs were summed in full
  (about twice the real values with 48-h windows and a 24-h overlap); a last
  window with fewer fuel periods than the others stopped the run with a
  broadcast error. The year now keeps only each window's committed steps,
  like the dispatch arrays, re-binned into periods of
  `primary_energy_resolution` hours from the start of the year, and the
  window costs count in proportion to those steps.
- **Electrolyzers with the same name no longer stop a run.** The
  multi-system merge keeps electrolyzer names, so two systems with an
  electrolyzer called `Elz` made the HDF5 export fail with "name already
  exists" after the first year. Electrolyzer datasets now get unique names
  like every other per-unit group.
- **One suffix for homonymous units.** The runner's unit lists suffixed a
  repeated name with ` (1)`, the HDF5 writer with `_2`, and the financial
  analysis looked for ` (N)`. Every place now uses ` (1)`, ` (2)`, ...: two
  generators named `Gas` are written as `Gas` and `Gas (1)` (files written
  before used `Gas_2`).
- **`--start-year` only relabels.** The Feb 29 rows dropped from leap-year
  demand, availability and inflow data followed the relabelled calendar, so
  relabelling 2027-2028 data as 2024 dropped 24 hours of 2027 and kept
  29 Feb 2028. They now always follow the data's own calendar
  (`date_start`).
- **`esfex.solve_dispatch(config, year=Y)` dispatches data year Y.** It ran
  the first data year labelled Y and moved the outage base year to Y, so
  scheduled interruptions given in horizon hours of year Y never applied. It
  now dispatches the (Y − year of `date_start`)-th year of the data with the
  run's own outage base year; a year before `date_start` raises
  `ValueError`. `Orchestrator.run()` takes a new `dispatch_years` argument
  (the same as the `ESFEX_OPS_ONLY_YEARS` debug variable) for this.
- **Reservoir inflows above 1 MW-eq were clipped to 1.** Inflow files were
  read with the availability loader, which clips capacity factors to
  [0, 1]. A new `load_inflow_profile` reads them as given (a missing file is
  an error instead of a flat 1.0).
- **The master problem reads the same profiles as the dispatch.** It loaded
  availability and inflow files itself without `date_start`, so multi-year
  leap-year data kept Feb 29 in the master while the dispatch dropped it.
  It now uses the dispatch's preloaded profiles (and the data calendar for
  any it reads from disk). Each myopic one-year master read the first year
  of a multi-year profile; it now reads its own year's block, and the TSAM
  clustering of every year reads that year's block too, wrapping around a
  shorter profile like the dispatch instead of falling back to the first
  year.
- **Initial RE share.** A renewable unit without an availability profile
  counted as 0 in the initial RE share (and in the cap on the operational RE
  target), while the dispatch runs it at full capacity. Both now count it
  at full capacity, and the cap reads the year's own profile block.
- **Development-zone emissions count against their system's CO2 budget.**
  In a multi-system run zone nodes are appended after every system's nodes,
  so they belonged to no system's budget. Each zone node now joins the
  system of the bus it connects to.

- **Fuel in transit is no longer lost between rolling-horizon windows.**
  Fuel shipped in a window's committed steps that arrived after them was
  paid but never delivered, and the next window saw no shipment made
  before it: with the default 48 h / 24 h windows and a transit of a day or
  more, a node fed only by a route was short at the start of every window.
  The fuel still in transit at the commit point is now carried to the next
  window (and from a year's last window to the next year) with the tank
  levels, and arrives there in its scheduled step.
- **A unit at several buses of a node burns the node's fuel once.** The
  fuel coupling was one constraint per bus against the same node fuel, so
  a unit at two buses (for example a technology built at two buses) only
  bought fuel for its largest bus and the rest of its output was free. The
  output is now summed over the node's buses.
- **Tank dispatch rate.** `max_hourly_dispatch_rate_fraction_of_capacity`
  forced zero draw at nodes without a tank (all their use ran on the
  shortfall penalty) and was applied per time step instead of per hour. It
  now applies only where there is a tank and is multiplied by the step
  length.
- **The master charges battery maintenance.** The dispatch charges a
  battery's `maintenance_cost` on every MWh charged and discharged; the
  master did not, and charged battery technologies neither maintenance nor
  throughput cost. All are now in the representative-day cost (monolithic,
  TSAM, multi-system, stochastic and Benders), and the stochastic
  `maintenance_cost` multiplier scales them too.
- **Candidate renewables' curtailment penalty is scaled to the year.** In
  the master it was added once per representative day instead of × 365 /
  days × step length (and without the step length under TSAM), so it was
  almost free next to the other operating costs.
- **Life extension in multi-system runs takes the unit's own candidate.**
  In a merged run every key is `{system}__{key}` and per-node costs are 0 at
  the other systems' nodes, so the named technology never matched and the
  first system's candidate was used: units of the other systems kept a
  life-extension cost of 0, with no warning. The candidate now comes from the
  unit's own system, and a unit whose candidate has no cost at one of its
  nodes is named in a warning.

- **The Studio no longer overwrites a configuration opened with
  `esfex studio -c`.** Autosave wrote straight into the `-c` (or `-o`)
  file, without a prompt, and cleared the unsaved-changes mark, so the CLI
  then reported "closed without saving". Worse, the `-c` file is loaded only
  once the map is ready; a Save, the close prompt or an autosave before that
  replaced the whole file with an empty `System_1`. Autosave now writes only
  `~/.cache/esfex/autosave.yaml` (also after File > Open) and leaves the
  unsaved-changes mark on; Save, Export As and Export Project are disabled
  until the `-c` project has loaded, and closing does not offer to save it
  meanwhile; and an empty project (no system, or only an empty placeholder
  system) is never saved over a file that defines systems.
- **`esfex studio -c a/cfg.yaml -o b/out.yaml` keeps the data paths
  working.** Relative demand, availability and inflow paths were copied
  unchanged, so `out.yaml` pointed at files that do not exist next to it.
  Saving to another folder now rewrites them relative to the new file when
  the data lies under its folder, and as absolute paths otherwise (also for
  the autosave copy and the temporary config of a Studio run). Export
  Project resolves them against the folder the configuration was loaded
  from, not the `-o` folder.
- **Realism check: the transmission bottleneck uses each node's own peak and
  no longer blames the grid for missing generation.** The max-flow test split
  the system peak by each bus's demand fraction divided by the sum of all
  fractions (which add up to 1 per node), so the demand of every node was
  wrong; and when installed capacity was below the peak (a greenfield
  project) the shortfall was reported as a transmission bottleneck. Each
  node's peak is now split over its own demand buses, and only demand the
  installed generation could serve but the network cannot deliver is
  reported; capacity below the peak stays a Generation finding.
- **Realism check: no more "duplicate plants" made of one key's per-node
  instances.** `gas_n1` … `gas_n8` share their key's name and were grouped
  as one plant counted eight times (one case showed groups of up to 57
  units). Units now match only within 15 km, never within one generator key,
  and a key with instances in several nodes is not compared; besides an
  identical name, same-fuel neighbours must share a distinctive name word,
  so two different "Parque Fotovoltaico" plants or unnamed OSM turbines next
  to each other are not flagged.
- **The interruptions calendar covers the whole simulation horizon.** It
  spanned one year (8760 h) and clamped every edit to it, so a window could
  not be placed after the base year, although outage hours count over the
  whole horizon; and its base year was always 2025. It now starts on
  1 January of the year of `date_start` and spans the 25 years a Studio run
  simulates (more if a window is already scheduled later), with a year axis
  for multi-year horizons.
- **A power line and a fuel route between the same two nodes are no longer
  reported as duplicate inter-system links.** The duplicate check ignored
  the link type (and the fuel); it now compares links of the same kind only.
- **Deleting the last inter-system link or the last stochastic scenario now
  persists.** An empty list was not written, so the loaded file's links or
  scenarios came back on the next load. The saved file now holds exactly
  the Studio's links and scenarios, `[]` included.
- **The Risk & Resilience Workbench's climate and hazard scenarios are
  saved.** Apply stored them on attributes the global settings did not have,
  and the serializer never wrote them, so they were lost on save. They are
  now kept in the global settings, saved as `risk.climate_scenarios` /
  `risk.hazard_scenarios` and read back on load (keys the schema does not
  know are dropped; climate probabilities are rescaled to sum to 1 so the
  file still loads).
- **Studio risk defaults match the schema.** A new project used a base
  temperature of 18 °C and heating / cooling coefficients of 0, while the
  `risk:` block defaults to 24 °C, 0.5 and 2.5 %/°C; the Studio now uses the
  schema's values (also in the Workbench's climate tab), and the
  coefficient labels say %/°C instead of MW/HDD and MW/CDD.
- **Grid Builder demand step: no crash when no forecast or no node is
  available.** A loop variable named `tr` hid the translation function, so
  the "run the demand forecast first" and "no nodes" messages raised
  `UnboundLocalError`.

- **Inter-system fuel routes are fuel routes.** A fuel route traced in the
  Studio between two systems was saved as an electrical link (no type, no
  fuel), came back as a transmission link after reloading, and the run
  turned it into a power line. `meta_network.systems_links` entries now
  have `link_type` (`transmission`, the default, or `fuel_route`) and
  `fuel`; the Studio saves and reloads both, and the link form has a fuel
  selector for fuel routes. On merge, each connection of a fuel route link
  becomes two one-way primary-energy transport routes between the two
  nodes (capacity = `existing_capacity_MW` in fuel units/day,
  `transport_cost` = `cost_per_mw_km`, `losses_fraction` = `loss_factor`
  per 100 km, length = `distance_km`); it adds no electrical line,
  adjacency or transfer investment. Route investment follows the fuel's
  `fuel_infrastructure`, so the link's `max_investment_MW` and
  `investment_cost_per_MW` are not used (a warning is logged when set). A
  fuel route without a fuel is ignored with a warning, and the Studio
  validation flags it.

- **Reservoir pumping on multi-bus nodes.** The DC-OPF and AC-OPF bus
  balances looked up a reservoir's capacity by node index in per-bus
  arrays, so the pump of a reservoir off its node's first bus was left out
  of the balance: pumped water was free.
- **Built technology capacity keeps the technology's bidding curve.** The
  virtual generators that carry master investments into the dispatch got
  the flat `fuel_cost` only; they now carry `fuel_cost_curve`. A curve at a
  bus where a unit has no capacity no longer raises an error in the
  dispatch.
- **Development-mode dispatch could buy a 0-MW line but not use it.** The
  flow on a candidate corridor below 0.1 MW stayed fixed to 0 even after
  investment (Julia API only; the runner dispatches in economic-dispatch or
  unit-commitment mode).
- **Benders load-shedding penalty cap** iterated the per-bus load-shed
  variables by node count.

- **Fuel-cost multiplier and fuel-cost curves.** In a stochastic scenario,
  `fuel_cost` and `fuel_price_growth` did not scale generators that use a
  piecewise fuel-cost curve; they do now.

- **Yearly energy and CO2 totals with steps longer than 1 h.** The
  dispatch summed MW (and tCO2/h) per step for total generation, demand,
  curtailment, load shed and CO2, so with `resolution_hours > 1` every
  yearly total was divided by the step length: a 24-hour-step run reported
  22,417 t of CO2 for a real 538,000 t. This affected `YearResults`
  (`emissions`, `total_generation`, `total_demand`, `load_shed`), the HDF5
  scenario attributes and `summary_results` / `global/summary_results`,
  and the runner's `gen=… MWh` / `CO2=… t` log lines. The totals are now
  the step values times the step length. The `CO2_emissions` dataset
  stays a per-step rate, like the MW datasets; its `units` attribute now
  says `tCO2/h` (it said `tonnes CO2`) and the readers multiply it by
  `temporal_resolution_hours`, as before. Hourly runs are unchanged.
- **CSV export of multi-node results.** `esfex export -f csv` stopped with
  `ValueError: Must pass 2-d input` on any multi-node run, at the 3-D
  `power_flow` / `transfer_margin` datasets. These are now written with
  one row per node pair (`from_node`, `to_node`, then one column per
  step), scalar datasets as one cell, and nested groups
  (`technology_selling_prices/<gen>/`, `n1_security/trans_reserve_duals/`,
  `primary_energy/`) as nested folders instead of being skipped.
- **Rolling-horizon `power_flow`, `transfer_margin` and N-1 duals.** These
  series were joined window by window including each window's overlap
  tail, so they had more steps than the year (`power_flow` of
  `(3, 3, 10008)` for 8760 h) and drifted out of step with every other
  array. They now keep only the committed steps. A transmission N-1 dual
  (or the generation N-1 dual) that binds only in some windows is
  zero-filled in the others instead of being concatenated short.
- **Inter-system flows with a bus network.** `inter_system/.../power_flow`
  read the bus indices of each line as node indices, so when buses differ
  from nodes the flows between systems were attributed to the wrong
  systems or lost. Line ends are now mapped bus → node → system. The
  scenario `transfer_margin` dataset had the same mix-up and is now
  aggregated to node pairs like `power_flow`.
- **HDF5 per-unit dataset names.** `technology_selling_prices/` used the raw
  generator name, so a name with `/` (`North/Gas`) created nested groups,
  and two generators with the same name overwrote each other. In the battery
  groups (and in the other per-generator groups outside `generation/`) two
  units with the same name made the HDF5 write fail. Every per-unit group
  now uses the same `/`-free, unique name per unit (`North - Gas`, `North -
  Gas_2`, ...).
- **`num_years` in unit-commitment runs.** The HDF5 root attribute stored
  the requested number of years, although unit-commitment mode runs only
  the first; it now stores the number of years simulated.
- A missing open solver no longer suggests `] add <Package>`: the message
  points to `esfex add-solver` for Gurobi, CPLEX and Cbc, and to
  reinstalling ESFEX's Julia project for the solvers that ship with it.
  Docstrings: `aggregate_demand_to_resolution` returns the MEAN per period
  (it said MAX), and the `compile` argument of `initialize_julia()` is
  documented as unused.

- **Excel demand: the first row is data again.** A run read Excel demand
  files with the first row as a header, so a file without a header lost
  its first hour and every later hour moved up by one. The run now reads
  CSV and Excel the same way, from the first row; leading rows with text
  (a header such as node names) are skipped, so files with or without a
  header give the same hours. Availability files follow the same rule (a
  header row used to make the profile fall back to a constant 1.0). A
  text cell below the header is reported as
  `non-numeric value in data row <n>`.
- **Multi-year availability profiles in the dispatch.** The dispatch
  looked up availability and reservoir inflow by the hour of the year, so
  every year used the first 8760 rows of a multi-year profile while the
  master used each year's own rows. The dispatch now indexes profiles by
  horizon hour, wrapping around like the master.
- **`load_demand_data(..., year_to_load=Y)`** returned the file's first row
  followed by the rows of year Y (off by one), and used calendar years of
  8784 h. It now returns the 8760-row block of year Y, raises `ValueError`
  for a year outside the data, and reads the rows a run reads.
  `DemandDataManager` also indexes 8760-row model years.
- **Custom constraints: integers on a unit axis.** An integer index on a
  generator, battery or technology axis was rejected as an unknown name,
  even when it matched a key such as `"1"`. Names now match as strings
  (also `"2030"` on a year axis), and an integer that is not a key is the
  unit's 1-based position.

- **Studio edits of system settings were lost on reload.** The Studio saved
  settings such as `target_re_penetration`, `min_annual_increment`,
  `max_annual_increment`, `force_replacement`, `inertia_limit_threshold`,
  `sim_rooftop` and `ev_initial_soc` twice: the value the file was opened
  with under the upper-case alias (`TARGET_RE_PENETRATION`) and the edited
  value under the field name. The alias won on the next load, so the edit
  was discarded. The Studio now writes each setting once, and the loader
  uses the field name when a file has both (with a warning if they differ),
  which recovers edits in files saved earlier.
- **Risk settings reset on the second save.** The Studio wrote the `risk`
  block but did not read it back when opening a project, so the next save
  replaced it with the defaults. It now round-trips. The block is documented
  as Workbench-only: the optimization reads neither it nor `risk.enabled`.
- **SLD frequency gauge ignored the system's frequency keys.** It used fixed
  values (load damping 0.01 pu, ROCOF limit 2 Hz/s, 50 Hz and 49 Hz with
  results loaded). It now uses `load_damping`, `rocof_limit`,
  `frequency_nominal` and `frequency_nadir_limit` of the edited system; a
  nominal frequency left at 50 Hz follows the buses' frequency and a nadir
  limit left at 49 Hz becomes 1 Hz below nominal.
- **HiGHS offered for the SOC and QC AC-OPF formulations.** HiGHS rejects
  second-order cone constraints, so these runs failed at the first solve.
  The Studio no longer offers it for `acopf_soc` / `acopf_qc`.
- **`esfex run --mode/--solver` accepted any value.** An unknown mode or
  solver was written into the configuration unchecked. Both are now checked
  against the values the configuration accepts (the solver name is
  case-insensitive), the help lists all of them, and the verbose header
  prints `Mode: (from config)` instead of `Mode: None`.
- **`esfex studio -o` had no effect.** File → Save now writes to the `-o`
  file, or to the `-c` file when `-o` is not given (it used to ask for a
  path), and relative data paths resolve against the `-c` file's folder.
  `launch_studio()` returned `None` even after a save; it now returns the
  saved configuration.
- **`Orchestrator(config_path="x.yaml")` with a string** raised
  `AttributeError`; a `str` path now works like a `Path`.
- **`environment.yml` pinned Python below 3.13** although ESFEX supports
  3.13; it now allows the same versions as pip (3.10–3.13).
- The loader names each generator that receives the non-fuel O&M adder in
  the log (INFO), with the resulting `maintenance_cost`.

- **Plugin commands work.** `esfex <plugin name> ...` failed with "No such
  command": the CLI only discovered plugins and never loaded them, so
  `get_cli_commands()` was never called. When `esfex` starts with a command
  that is not built in (or with `--help`), it now loads the enabled, trusted
  plugins and mounts their commands; `esfex --help` lists them. Built-in
  commands such as `esfex run` do not load plugins at startup. A plugin that
  fails to load, returns something other than a Typer app or is named like a
  built-in command is skipped with a message, and the other commands keep
  working.
- **Plugin configuration hooks are called.** `get_config_schema()` and
  `on_config_loaded()` were defined but never called. When a run starts, each
  plugin's `plugins.<name>` section is validated against its schema (an
  invalid section stops the run with an error naming it) and
  `on_config_loaded(config)` is called; the Studio does the same when it
  starts with a config file and logs invalid sections as warnings.
  `context.config` is updated before the call.
- **Plugin tree categories, forms, toolbar actions and map layers appear in
  the Studio.** The plugin manager looked for the main window's panels under
  names it does not have, so these four hooks were never called. A plugin
  category now appears in every system of the element tree (also in systems
  added later, with its label), and `element_tree.add_plugin_element()` adds
  elements to it whose selection shows the plugin's form. Returned toolbar
  actions are added to the toolbar.
- **`esfex.solve_master()` and `esfex.solve_dispatch()` in the Python console
  run.** Both raised `TypeError` (the adapters were built without their
  demand and horizon arguments). They now go through the runner:
  `solve_master()` returns the master problem's investments, retirements,
  cumulative capacities and RE targets per year; `solve_dispatch()` dispatches
  one year with the configured units and returns its `YearResults`. Both take
  `solver=None` (keep the config's solver) and an `output_dir`.
- **`esfex.load_results()` reads current results files.** Only `demand`,
  `power_flow` and `curtailment` matched the HDF5 layout; generation held
  dataset names and prices, storage, investments, summary and the unit names
  came back empty, so `esfex.plot.generation_mix`, `prices` and `investments`
  drew nothing. Generation and battery state of charge are now
  `[unit, step]` arrays summed over nodes, prices are the nodal prices,
  investments are MW per technology name and year, and summary holds each
  year's scalars. A new `years=` argument limits what is read.

- **Renaming a system.** The rename did not reach the inter-system links,
  Global Settings > Systems to Simulate or the saved `meta_network.systems`,
  so the renamed system dropped out of Validate and Run, its links pointed to
  a missing system and the saved file no longer loaded. Settings the Studio
  does not edit were also lost. All these references now follow the rename,
  the system keeps its position, and renaming onto an existing name shows a
  message instead of raising an error. Save drops names that are not
  systems of the project from `meta_network.systems`, and stochastic
  scenarios are written to the first simulated system, where they are read.
- **Inter-system links keep their impedance on reload.** Opening a project
  or importing systems restored links without `reactance_pu` /
  `resistance_pu` (and, on import, without the electrical metadata and
  style), so they fell back to the defaults. Imported links also get fresh
  ids instead of reusing ids already in the project.
- **SLD Run All N-1 and Run Screening.** Both buttons failed (a missing
  analyzer method, a wrong call signature, attribute access on dicts, and an
  undefined logger that turned every error into a crash). They now report
  the number of contingencies and violations (N-1), the stressed N-1-1 pairs,
  or the contingencies above the PI threshold with the worst one. The
  N-k labels were untranslated. The N-k options of Global Settings (depth,
  redistribution, PI threshold, transformer and battery contingencies,
  critical line threshold), which were saved but used nowhere, now preset the
  SLD Analysis panel and select which elements are tripped; the optimisation
  does not use them, and the form says so.
- **SLD time controls after Analysis.** Switching Analysis off left the
  year, hour and playback controls disabled; with results loaded they come
  back and the diagram shows the results again.
- **Geo imports in a projected CRS** (for example a UTM shapefile, or a
  GeoJSON with a projected `crs` member) are reprojected to WGS84 instead of
  being drawn in the wrong place.
- **Degradation labels.** The generator, battery, electrolyzer and AC/DC
  converter forms labelled degradation in %/yr while the value is a fraction
  per year; the labels now say frac/yr.
- **Reservoir section for new hydro units.** The generator form only showed
  the Reservoir section when a reservoir capacity was already set, so a hydro
  unit created in the Studio could never get one. It now shows for fuel
  Water too.
- **Fuel route waypoints.** Clicking empty map space while tracing a fuel
  route now adds a waypoint, as for transmission lines.
- **Script editor.** `Ctrl+Enter` runs the current script (the Run tooltip
  announced it); the auto-indent preference works; editor preferences apply
  from startup, not only after the Preferences dialog is closed.
- **Interruptions calendar dates.** Hours were turned into dates with the
  real calendar, so in a leap base year every date after 28 February was a
  day off. Dates now follow the model calendar (8,760 h per year, no
  29 February).
- **Building-footprint demand split (Grid Builder).** Each node's bus split
  counted every building in the domain, snapped to that node's own buses,
  which biased the split of multi-node domains. Each building now belongs to
  the node of its nearest bus, and only a node's own buildings set its split.
- **GEM plants with a blank status** are kept, as documented; an early
  status filter dropped them, and kept "construction" / "mothballed" rows only
  to skip them later.
- Grid Builder texts: the demand step header said "Step 6" (it is step 3);
  tooltips no longer mention an auto-connect step that no longer runs; the
  national-demand override tooltip says what 0 does for each forecast
  engine; the "Populate from Nodes" tooltip says what the button does.

- The dataset root (`ESFEX_DATA_ROOT`) defaults to `~/.esfex/data`. It
  defaulted to a maintainer-local volume, so the Grid Builder's Geofabrik
  and OSM tile caches and the CMIP6 cache failed for other users.
- Config-mode sensitivity parameters now all change the run:
  `invest_cost_transmission` (node corridor, development-zone and
  inter-system link costs), `maintenance_cost`, `carbon_price`
  (`co2_cost`) and `demand_growth` (now the demand level, `demand_scale`)
  had no effect and got zero indices. `fuel_price_growth` is no longer
  offered (a run has no fuel price escalation to vary), and a parameter
  key without a config field raises an error.
- Sensitivity analysis: config mode now reports the investment KPIs
  (`inv_gen_total`, `inv_bat_total`; they were always NaN and so got
  zero indices), reads only the newest results file of a run directory
  (a reused directory summed earlier runs in), and runs the number of
  years set in the new **Years per run** option or `years` argument (it
  always ran 25). A KPI with failed evaluations gets no indices (NaN, with
  the count in `n_failed`) instead of indices computed with 10 × the
  largest value standing in. LP mode's `inv_bat_total` no longer adds MWh
  to MW. `esfex.sensitivity()` in the scripting console works (it raised
  a TypeError with `parameters` and analysed nothing without).
- Trusted plugins load on every start. Their hash included the
  `__pycache__/` Python writes on first import, so every installed plugin
  was skipped from the second start on. Bytecode and `.git/` are no longer
  hashed, and plugins are imported from source only. Untrusted plugins can
  be approved with the new **Trust** button in the Plugin Manager or
  `esfex plugin trust NAME`; both show which plugins are untrusted.
- In a merged multi-system run, a system without `transmission_lines_geo`
  keeps its `nodes_connections` in the dispatch (they become lines). Its
  internal links used to vanish from the dispatch as soon as the merged
  network had any line, such as an inter-system link, islanding its nodes
  while the master still planned with them.
- Life-extended capacity is derated by `risk_coefficient` in the master's
  capacity adequacy constraint (it counted at full rating once a unit passed
  its lifetime).
- Generator, battery, primary-energy source and penalty fields written by the
  Studio (droop, risk coefficients, reservoir and cascade fields, cost curves,
  `throughput_degradation_cost`, `soc_violation`, ...) are no longer dropped
  when a configuration is loaded.
- Generator types are normalised (case, translated Studio labels) before
  validation instead of being rewritten to `Non-renewable`.
- A battery's `Availability` file is kept when loading.
- Development zones work in multi-node and multi-system configurations; zones,
  custom constraints and outage schedules survive the merge of systems.
- Scheduled outages created in the Studio apply to the right unit and node.
- EV: driving consumption is no longer divided by 1000 twice; all categories
  contribute (weighted) to the fleet parameters; the V2G availability profile
  and the fleet size follow the S-curve growth; profiles are reproducible
  (seeded); driving energy is taken from the fleet SOC; V2G compensation is no
  longer subtracted from the objective a second time.
- Rolling horizon: storage, unit status, ramp and reservoir state are carried
  over from the end of the kept part of each window, at the right bus (also
  with network reduction), and inherited battery energy is passed in MWh.
- Network reduction keeps buses that host equipment and remaps bus indices.
- The electrolyzer is limited to its rated power in the dispatch.
- The native AC bridge works (it previously always fell back to DC), and AC
  contingency analysis restores generator output after each case.
- Topology: every node keeps at least one bus, and per-node arrays are mapped
  onto the bus network instead of being read positionally.
- Grid Builder no longer deletes islanded subsystems (for example ones linked
  only by HVDC) before demand is assigned.
- Studio projects resolve availability files like demand files, so runs from
  the GUI keep their availability profiles.
- Results Viewer: demand is read with the right orientation (fixes the Net
  Load Heatmap, demand line and Commitment Heatmap); chart titles removed, long
  labels shortened to fit, and Hourly Dispatch uses the Overview's names and
  colours.

- **Electrolyzer water cost is charged.** `water_cost` (\$/kg H2) was never
  used. The dispatch and the master now charge it on the hydrogen produced.

- **The master prices candidate technologies with their offer curve.** A
  technology's `fuel_cost_curve` was converted for the master problem and
  then never used: the master charged the technology its flat `fuel_cost`
  on every MWh, while the dispatch priced the capacity built from it with
  the curve, so the plan was made with a different marginal cost than the
  one it was operated at. The master now splits the technology's output
  into the curve's segments (segment *k* capped at its fraction of the
  cumulative capacity, times the availability for renewables) and charges
  each segment its own price, on every bus of the node. The Benders
  subproblems do the same and include the segment caps in their cut
  gradient, and stochastic scenarios scale the curve with the fuel-cost
  multiplier like the generators' curves.

- **Investments keep their bus with `network_reduction`.** The reduction
  renumbers the buses it keeps, and the master's per-bus results came back
  on the reduced numbering but were read as the system's own buses; the
  dispatch, in turn, read the units built from master investments (laid out
  on the system's buses) as reduced-bus arrays. New capacity could land on
  the wrong bus or at another node (a two-node system with one pruned
  connection bus put node 0's investment at node 1). The master's results
  are now laid out on the original buses, and the dispatch maps built units
  onto the reduced buses (capacity on an eliminated bus goes to the retained
  bus of the same node with the largest `demand_fraction`). This affects
  bus-level masters (a one-node system with several buses, or development
  zones) and every dispatch with the reduction on.

- **Myopic years keep earlier builds at their bus.** On a bus-level master,
  capacity built in an earlier myopic year was added to the next year's
  model as one unit per node, which the adapter placed at the node's first
  bus; behind a weak internal line that capacity was stranded and the next
  year built it again. Each bus with new capacity now gets its own unit
  (`{technology}__built_y{n}__{bus_id}`) pinned to that bus.

- **Unclassified shed demand is priced like the sectors around it.** Node
  demand that no sector accounts for (sector shares that do not add up to
  the node's demand) was shed at VOLL × 1, below every sector's criticality
  multiplier, so the optimizer always shed it first. It is now priced at
  the demand-weighted mean of the node's sector multipliers in that step
  (1 where no sector has demand), in the dispatch and in the master's and
  Benders' representative days.

- **Inter-system links charge their operating cost in the dispatch.** In a
  merged multi-system run each transmission link became a plain line and its
  `cost_per_mw_km` was dropped, so energy crossed the link for free. The
  merge now sets the link line's `cost_per_mw_km` (the field the master
  already reads), network reduction carries the per-MWh cost to the merged
  lines, and the dispatch charges `length_km × cost_per_mw_km` on |flow|
  (DC power flow; reported as `line_flow_cost` in the cost breakdown and the
  dashboard waterfall), as the master does. Configurations that used large
  placeholder values for `cost_per_mw_km` (documented as "not used") now
  pay them.

- **The dispatch charges the converters' variable cost.** The objective was
  built before the AC/DC and frequency converter variables existed, so their
  `variable_cost` was never charged and `converter_cost` was always 0. It is
  now added once the converters are built, in every power-flow mode.

- **Start-ups cost their full price in the dispatch.** The objective
  prorated each start-up by the window's share of the year (a 24 h window
  charged 24/8760 of `start_up_cost`), while the cost breakdown reported the
  full amount; unit commitment started units almost for free. Start-ups are
  now charged in full, like the breakdown.

- **A primary-energy node without a tank no longer stores fuel.** The level
  of a node with no tank capacity had no upper bound, so it worked as a free
  tank within each window (fuel bought or shipped early kept for later
  hours). Its level is now bounded by 0: fuel there passes through within
  the step.

- **`pe_electrolyzer_cost` reports the electrolyzer cost again.** It was
  always 0 after the primary-energy electrolyzer model was removed. When the
  electrolyzers feed the `Hydrogen` tank it now shows their cost as charged
  by the dispatch; it is the same money as `electrolyzer_cost` (reported
  twice, charged once).

- **Docs:** the constraint catalog no longer says the N-1 slacks are free
  (they have been priced since the N-1 fix); the HDF5 `total` cost is
  described as the objective value.

- **Bus-level master results are summed onto nodes.** On a master that
  solves on buses (a one-node system with several buses, or development
  zones), the investment keys `tech_investment_power_{t}_{b}` (and the
  battery and transmission ones) and the life-extension arrays are indexed
  by bus. The results summary printed after the master, the MGA export and
  the `investment_*` attributes of the results file (read by the results
  map and dashboard) took that index as a node and dropped every bus index
  past the node count, so those investments vanished. They are now mapped
  to the bus's node (`buses[b].parent_node`) and summed; transmission built
  between two buses of one node is left out of the node-level attributes.
  The summary's investment columns are now labelled with the candidate
  technologies (they used existing generators' names and dropped
  technologies past the generator count). A unit's `retirement_gen_{g}` is
  now the share of its capacity retired (it was the mean of the retired
  flags over all buses or nodes, including those where the unit has no
  capacity), and the Studio's retirement charts multiply it by the unit's
  total `rated_power` (they used the mean over nodes).

- **Rolling-horizon year totals count each window's committed steps.** A
  window solves its kept steps plus an overlap tail that the next window
  solves again; the year's objective, cost breakdown, generation, demand,
  curtailment, load shedding and CO2 took each window's whole-window total
  times `kept / window` steps, mixing the overlap hours in (on a load that
  grows through the window the year's demand came out 8 % too high in a
  test, while the dispatch arrays were right). Each window's values are now
  taken over its committed steps only: a cost counts for the steps it
  belongs to, a cost without a step (investment annuities, CO2-budget slack)
  for the window's committed share, a primary-energy period for the share of
  its steps that the window keeps, and fuel drawn from a tank is valued
  from the window's start to the end of its kept steps. The primary-energy
  cost totals (`total_fuel_cost`, `total_transport_cost`,
  `total_loss_penalty`) follow the same rule. `PowerSystemAdapter.
  get_solution_values(keep_steps=..., primary_energy=...)`,
  `PrimaryEnergyAdapter.get_results(keep_steps=...)` and the Julia
  `extract_solution(...; committed=committed_steps(...))` /
  `extract_primary_energy_solution(...; keep=...)` take the committed steps.
  `n1_security_cost` is still a whole-window figure counted for the window's
  committed share.
- **Dispatch profiles missing from the runner's cache are read like the
  runner's.** When a unit's `availability_file` was not preloaded,
  `PowerSystemAdapter` read the whole file without the data calendar
  (`date_start`, Feb 29) and without slicing the window, so every window got
  the first hours of the file whatever its year and start hour; a relative
  path was resolved against the current directory. It now uses the runner's
  reader (`esfex.io.demand.load_run_availability`) with the configuration's
  directory (new `config_path` keyword, passed by the runner) and slices the
  window as for a cached profile; technology units built by the master that
  match no cached file are read the same way instead of running at
  availability 1.
- **Rooftop solar settings reach rooftex.** The runner passed only
  `adoption_scenario`, `weather_variability` and `simulation_seed` to
  rooftex; `performance_ratio`, `systems_per_node`, `avg_system_size`,
  `initial_adoption`, `max_adoption` and `adoption_rates` were validated and
  ignored. They are now passed (unset or empty fields, as the Studio writes
  them, keep rooftex's defaults), so results change for configurations that
  set them. The multi-system merge also re-keyed `max_adoption` and
  `adoption_rates` by node index although they are keyed by scenario
  (`low` / `medium` / `high`), which dropped every value; it now keeps the
  first system's (warning when another system's differ), and a per-node list
  that no system sets stays unset instead of becoming zeros. The cost fields
  (`cost_per_kw`, `cost_reduction_rate`, `o_and_m_cost`) still have no
  consumer: rooftop solar is behind the meter, with no investment decision
  to price.

- **The map no longer throws away your edits after a renderer crash.** When
  the Studio's map page crashed (WebEngine render process), the reloaded map
  repopulated the whole project from the file loaded at startup, so every
  change made since loading was lost. The map is now redrawn from the
  project as it is in memory; the file is only read again when the crash
  happened before the project had been loaded at all.

- **Flat `dc_*` power-flow keys are read in any case.** The legacy system
  keys `dc_base_impedance`, `dc_reactance_per_km`, `dc_voltage_level_kv`,
  `dc_max_angle_diff_deg` and `dc_slack_bus` were read only as written in
  lower case or all upper case; a mixed spelling such as `DC_base_impedance`
  was dropped without a warning (the unknown-key check accepted it). The
  loader and the unknown-key check now share one table of the loader's
  key translations (`esfex.config.legacy_keys`), and penalties are read
  from every `PenaltiesConfig` field instead of a hand-kept list, so the
  two cannot drift apart again.

- **`invest_cost_conventional` scales conventional technologies again.** In
  a stochastic master the multiplier for conventional (non-renewable)
  candidate technologies was overwritten by `converter_invest_cost`, so
  those technologies were priced with the converter multiplier and
  `invest_cost_conventional` had no effect. Each multiplier now scales only
  its own builds.

- **Master fuel routes deliver what they ship.** The master's fuel block
  applied each route's transit delay inside its cyclic representative day,
  so shipments that left in the day's last steps never arrived: they were
  paid for and lost, and the master bought fuel shortfall or over-sized the
  route instead. The master now has no transit delay, as documented (with
  one supply period a day the flow leaves evenly, so wrapping the delay
  around the day would deliver the same). The dispatch keeps its delays.

- **Fuel supply limits are right at steps longer than 1 h.** A source's
  annual `max_availability` was prorated to each supply period by its number
  of steps instead of its hours, so with 2 h steps a period got half its
  share (a third with 3 h), in the master and the dispatch. The proration
  now uses steps × step length, like the non-electric demand.

- **The year's investment total counts every build.**
  `total_investment_by_year` of the master result (and its Python
  conversion) left out
  transmission and the master's fuel storage, route and electrolyzer
  builds. They are now included.

- **Inter-system link flow cost per line in the master.** The master charged
  a link's flow cost on every line and transformer between the same pair of
  buses; the dispatch charges it only on the link line. The master now reads
  each line's own `flow_cost`, as the dispatch does (and
  `transmission_cost_per_mw_km` scales it per scenario). The
  `line_flow_cost` field of `MasterProblemInput` is gone.

- **Flat offer curves set the price.** A `flat` `fuel_cost_curve` whose
  `flat_price` differs from the unit's `fuel_cost` (or any single-block
  curve) was ignored, and the unit was priced at `fuel_cost`, for existing
  generators and candidate technologies, in the master and the dispatch.
  Such a curve now prices the output at its own price. A flat curve without
  `flat_price` still costs nothing extra (no segment variables).

- **Reservoir capacity built by the master is used.** The master charged
  `reservoir_invest_cost` for reservoir expansion but its representative
  days never saw the larger reservoir, and the built capacity never reached
  the dispatch or the next myopic year. The master's level band now includes
  the capacity built up to each year, the dispatch gets it as existing
  reservoir capacity from its build year on (perfect foresight and myopic),
  and a myopic year's master counts earlier builds and has that much less
  left to build. Master results report it per year as
  `reservoir_investment_{g}_{n}` (MWh; HDF5 scenario attribute
  `investment_reservoir_investment_{g}_{n}`, per node). Benders subproblems
  see the built capacity too.

- **Benders reaches the monolithic master's plan.** With
  `master_problem.solver_method: benders`, the subproblems left out several
  terms the monolithic master has, and the cuts did not see several master
  decisions, so Benders planned a different system:
  - **Converters** carried no power in the subproblems, so load behind a
    converter was shed, and converter capacity was charged but never built.
    The subproblems now model AC/DC and frequency converters at their rated
    power plus the MW the master builds, with their variable cost, and the
    cuts price converter builds.
  - **CO2 budget.** The subproblems ignored each system's annual CO2 budget.
    The budget couples all representative days of a year, so the Benders
    master now shares it out: one variable per system, year and day, the
    share of the budget the day may use (the shares sum to at most 1). Each
    subproblem holds the day's emissions, scaled to the year, to its share
    plus a violation slack at the system's `co2_budget_violation` penalty.
    Summed over the days this is the monolithic budget with the same
    penalty, so both reach the same optimum; the cuts tell the master which
    days a tonne of allowance is worth most on.
  - **Inter-system link flow cost** (`cost_per_mw_km`) and **LP start-ups**
    (`use_uc_in_dispatch`) were free in the subproblems; they are now
    charged as in the monolithic master.
  - **Curtailment of candidate renewables** was not charged
    `curtailment_cost` in the subproblems, unlike the monolithic master
    (with `max_curtailment_ratio` < 1). It is now, and the cut includes the
    curtailment cost each MW of capacity adds.
  - **Reservoir builds** were charged by the Benders master but the
    subproblems kept the reservoir at its existing size, so Benders never
    built reservoir capacity. The subproblems' level bounds now include the
    MWh the master built, and the cuts price it.
  - **Line builds, life extension and the RE ratio** had no gradient in the
    cuts, so Benders never built transmission or extended a unit's life on
    operating grounds, and the subproblems used the master's RE ratio
    instead of the year's target as the RE floor. Every master quantity a
    subproblem reads is now a copy variable whose dual enters the cut, and
    the subproblems apply both RE floors (target and ratio) like the
    monolithic master.
  - Because every such quantity now has a gradient, a cut is added for every
    year in every iteration; a plan with no investment option used to run to
    `benders_max_iterations` without converging.
  - **Cut coefficients were scaled down twice.** The Benders master divided
    every cut coefficient by 10⁶ on the assumption that costs arrive in $,
    but the bridge already sends them in M$. Gradients per MWh (reservoir,
    fuel tank) or per tonne fell below the solver's 10⁻⁹ coefficient
    tolerance and were dropped, so the master never saw them. The recourse
    variables are now in the input's cost units.

  A master or subproblem that fails to solve is now written as an LP file
  only with verbose output, to the system's temporary folder (it was always
  written to `/tmp`).

- **Studio: a one-node fuel tank outage stays on its node.** The outage
  calendar's windows had no node, so loading and saving a project turned a
  `fuel_storage` window at one node into a window on that fuel's tanks at
  every node. The node is now kept through load, the calendar and save.

- **Studio: OK in the interruptions calendar no longer deletes the
  schedule.** The dialog started from an empty schedule and filled it only
  when the page reported an edit, so opening the calendar and pressing OK
  without editing removed every outage window. It now starts from the
  project's schedule.

- **Builds of years the dispatch skips reach the later years.** With
  `Orchestrator.run(dispatch_years=...)` (or `ESFEX_OPS_ONLY_YEARS`) the
  year loop skipped a year before adding the transmission and converter
  capacity the master built in it; those builds are per-year increments, so
  they were lost for every later dispatched year. They are now applied for
  skipped years too.

- **No false "ignored" warning for tank outages on entry-point fuels.**
  The outage check took the valid `fuel_storage` fuels only from
  `primary_energy_sources`; when the fuels come from `fuel_entry_points`
  (no `primary_energy_sources`), a window on one of them was reported as
  ignored although the fuel model applies it.

- **Rooftop solar keeps rooftex's defaults per system, and multi-node
  systems keep their rooftop solar.** Every multi-node or multi-system run
  goes through the system merge, which padded `rooftop_max_potential`,
  `systems_per_node`, `avg_system_size` and `initial_adoption` with 0 for
  systems (or nodes) that do not set them. Without `rooftop_max_potential`
  the merged list of zeros set every node's potential to 0, so rooftop
  solar disappeared from any multi-node system; a system without
  `systems_per_node` next to one with it got 0 rooftop systems at its
  nodes. Unset entries are now `null` and take rooftex's default at that
  node (initial adoption 0.05; the potential rooftex draws where the
  system/size lists are missing), a short list repeats its last value as
  rooftex does, and the nodes of a system without rooftop solar
  (`SIM_ROOFTOP` off or no `rooftop_solar_config`) get potential 0. The
  per-node lists now accept `null` entries.

- **Myopic electrolyzer builds retire after their life time.** The myopic
  master carried every electrolyzer build into all later years, while
  perfect foresight retires a build after the electrolyzer's `life_time`.
  A myopic year now gets only the builds still in service; its room to
  build is still reduced by everything built so far, as the
  perfect-foresight build limit counts every build.

- **HDF5 names of fuel results.** `primary_energy/fuel_for_power` replaced
  `/` with `_` in unit names, so a unit `A/B` collided with a unit `A_B`
  and its name differed from the unit's other datasets;
  `master_fuel_capacity` wrote raw fuel names (a `/` made nested groups)
  and electrolyzer keys without de-duplication. Both now use the results
  file's unit-name convention (`/` → ` - `, a clash gets ` (1)`), and
  `fuel_for_power/{unit}` uses the unit's name of the per-generator groups.

- **Flat battery discharge curves are priced.** A `discharge_cost_curve`
  that reduces to one segment (a `flat` curve with a `flat_price`) was
  skipped, so the discharge stayed at `throughput_degradation_cost`. It is
  now priced at its own price in the dispatch and in the master, as flat
  generator curves are (a flat curve at the battery's own throughput cost is
  still skipped, since it changes nothing).

- **Battery technology energy in the Benders cuts.** The cut gradient of a
  battery technology's energy now includes the duals of the day's initial
  and cyclic SOC constraints (both proportional to the energy built), not
  only of the SOC limit.

- **Configuration reference: battery `technology`.** It was documented as a
  label with no effect; it names the battery technology whose
  `invest_cost_power` prices life extension where the battery's own
  `invest_cost` is 0.

- **The Risk Workbench opens with the project's saved settings.** It always
  started from the defaults (expected value, CVaR α 0.95 and λ 0.5,
  independent combination, no scenarios), so a second **Apply** overwrote the
  saved `risk.*` values. It now loads the saved risk measure, CVaR α and λ,
  combination method and climate and hazard scenarios, and shows them in its
  controls.

- **Documentation.** The HDF5 schema lists the master's converter investment
  attributes (`investment_converter_investment_acdc_{c}` /
  `_freq_{c}`, MW). `gen_life_extension` / `bat_life_extension` of the master
  result are documented as what they hold, a 0/1 flag per node (1 while the
  unit is within its original `life_time`), not MW. Generator and battery
  `invest_cost` are no longer labelled deprecated: they price life
  extension, and a 0 is filled from the matching technology.

- **Reports value fixed O&M per MW·yr.** The per-hour LCOE now spreads the
  result hours' share of the fixed O&M over the energy produced (it added
  `fixed_cost` as if it were $/MWh); the financial analysis (cost
  reconstruction, per-technology and new-investment O&M) and the dashboard's
  per-system cost breakdown charge it on rated power for the simulated share
  of the year, including idle units, and the dashboard now includes the
  batteries' fixed O&M. The unit NPV helpers (`calculate_unit_npv` of the
  dispatch and the master) charge it per MW·yr too, and the battery NPV of
  the dispatch now includes its fixed cost.

- **Units past their lifetime retire in the dispatch, degraded or not.** The
  dispatch zeroed a generator or battery at the end of its `life_time` only
  when it had a degradation rate, so an undegraded unit the master retired
  ran on at full capacity in `economic_dispatch` and `unit_commitment` runs
  (and was charged fixed O&M on it). It now retires at the end of its
  lifetime as in the master; the reserves, curtailment and N-1 terms use the
  same power in service. In a `development` run the master's decisions stand:
  the capacity the master keeps (life extension included) reaches the
  dispatch with no end of life, and an existing battery past its lifetime
  gets the power and energy the master keeps (it was zeroed with a
  degradation rate, or kept in full without one).
- **Life-extended units are no longer reported as retired.** The master's
  retirement output (`gen_life_extension` / `bat_life_extension`, the HDF5
  `retirement_gen_{g}` attributes, `YearResults.retirements` and the log
  tables) read a flag that was 0 for every unit past its original lifetime,
  extended or not. It is now the share in service: 1 within the lifetime,
  and past it the share of the capacity the master keeps.
- **Multi-system runs: availability and inflow profiles at the right
  nodes.** A unit's availability file (generators, technologies, batteries,
  battery technologies) and reservoir inflow file has one column per node of
  its own system, but it was read as if it covered the merged node set: the
  second system's units got their profile at the first system's nodes and
  their last column repeated at their own. Each system's profile is now
  placed at that system's nodes.
- **CVaR α accepts the whole schema range.** The Risk Workbench's CVaR α box
  took only 0.80–0.99 and Global Settings' 0.01–0.99 in steps of 0.01, while
  `risk.cvar_alpha` may be any value in (0, 1): a saved 0.5 or 0.995 was
  shown and saved back changed. Both now take 0.001–0.999.

- **Studio save of a cost curve on a unit missing at some nodes.** A
  generator's fuel cost curve (or a battery's discharge curve) was written
  with `null` at the nodes where the unit has no instance, and the saved
  file then failed to load. Those nodes now get a flat curve.

- **N-1 security now applies to development runs.** `n1_security.apply_to_modes`
  lists simulation modes and includes `development` by default, but the
  dispatch only received its formulation (`economic_dispatch`, or
  `unit_commitment` with `use_uc_in_dispatch`), so the N-1 constraints (and
  `compute_security_cost`) were never applied in development runs. The
  dispatch now also receives the run's `simulation_mode` (new
  `PowerSystemAdapter` argument `run_mode`, by default the configuration's
  `simulation_mode`) and checks the list against it. A development run with
  N-1 enabled and the default `apply_to_modes` now has N-1 constraints in
  every window.
- **Development windows end with fuel tanks at least 10 % full.** The
  documented end-of-window rule of the primary-energy model (each tank at
  least 10 % full at the end of a development-run window, since there is no
  cyclic storage condition) never ran, because the fuel model also got the
  dispatch formulation instead of `development`. It now gets the run's
  simulation mode, and the rule also covers tanks the master built at nodes
  without a configured tank. Operations runs are unchanged.
- **Dashboard per-system costs use each unit's own costs.** The Studio
  dashboard rebuilt a system's fuel, fixed O&M, maintenance, start-up and
  battery maintenance costs by pairing the result datasets with the unit
  configurations by position, but HDF5 lists the datasets alphabetically and
  the batteries were taken from an unordered set, so with several units a
  unit could be charged another unit's costs. Datasets are now matched to
  their configuration by name (by position only in old files whose
  configurations carry no name).
- **The master reports its operating cost per year.**
  `MasterProblemResult.total_operational_cost_by_year` was always zero
  except with Benders: the monolithic, stochastic (expected value) and
  TSAM masters now fill it with each year's representative-day operating
  cost scaled to the year (undiscounted, in $ on the Python side). The
  master's solution summary in the log printed this zero next to an "NPV
  discrepancy" warning; it now shows the NPV of investment plus operation
  and, separately, the rest of the objective (annual asset costs and slack
  penalties).
- **Docs: the master builds the fuel infrastructure.** The primary-energy
  tutorial and the capacity-expansion formulation still said the master
  does not build fuel storage or transport (or has no fuel model) and that
  the dispatch builds them; since the master fuel block it is the other way
  round. Both are corrected, and the master-problem guide's investment
  table now lists fuel storage, routes and electrolyzers with their real
  keys and limits.

- **Units the master built are costed in the results dashboard, charts and
  financial analysis.** Their datasets have no generator or battery config,
  so the dashboard's per-system cost breakdown gave them no fuel,
  maintenance, start-up or fixed O&M cost, the Fuel Supply and Cash Flow
  charts matched them to another unit by a name suffix (or to none), the
  UC marginal-technology chart and the financial analysis's cost fallback
  and per-technology table paired them with another unit's config by
  position (h5py lists datasets alphabetically), and the investment metrics
  borrowed the costs of an existing unit of the same fuel. One shared lookup
  now resolves an `Investment <technology>` dataset to its technology's
  config, with fixed O&M ($/MW·yr) on the MW in service that year. A
  results file whose configs carry names no longer pairs an unmatched
  dataset with a config by position. Files written before this change have
  no operating costs for these units (the investment metrics still borrow
  them from a same-fuel unit).

- **The dashboard's per-system costs of every system after the first were
  0.** For a subsystem the configs were read with `range(num_generators)`
  over a view that keeps the global `generator_<i>` keys (so the second
  system's configs came back empty), and the arrays, already cut to the
  system's nodes, were cut again (to nothing). The results charts' config
  loaders had the same `range` problem. The per-system breakdown also read
  no start-ups for a subsystem, and priced battery builds with a generator
  technology's `invest_cost` (0) and no energy cost: battery power and
  energy builds now use `invest_cost_power` and `invest_cost_energy`.

- **Battery fixed O&M in the financial analysis.** The cost fallback (files
  without `cost_breakdown`) and the per-technology table now charge
  batteries their `fixed_cost` ($/MW·yr) on the discharge power, as the
  dispatch does; the per-technology table also reads each node's own costs
  (it took the first node's, which in a merged system is another system's
  zero).

- **Electrolyzer water cost label.** The Studio's electrolyzer form (all
  five languages) and its GUI page said $/m³; `water_cost` is charged per kg
  of hydrogen produced, so they now say $/kg H₂.

- **Fixed O&M of existing units on the capacity in service.** The results
  dashboard's per-system costs and the financial analysis's cost
  reconstruction (results files without a cost breakdown) charged the fixed
  O&M of existing units on their configured `rated_power`, also after the
  master retired them at the end of their life or kept only part of them by
  life extension, and without their degradation. They now use the MW in
  service the results file records.

- **System Metrics: installed capacity and reserve margin.** The chart's
  Total Installed Capacity and Reserve Margin summed the configured
  generators' rated power (averaged over the nodes, not summed), so the MW
  the master built and its retirements were missing. They now add up each
  generator's MW in service in the year over the system's nodes.

- **Results charts pair each unit with its own configuration.** The UC
  Hourly Dispatch, Net Load Duration, Ramp Distribution and Storage SOC
  charts and the dashboard's UC generation mix took the configuration of
  the unit in the same position as the dataset. HDF5 lists the datasets
  alphabetically and the units the master built have no configuration of
  their own, so a unit could be drawn with another one's fuel (a solar build
  counted as coal, and missing from the renewable net load). They now find
  each unit's configuration by name, or its technology's for a unit the
  master built. The Storage SOC chart's fallback capacity, for a battery
  without state-of-charge data, reads the battery's `capacity` (it read a
  field that does not exist). The per-unit investment groups
  (`gen_investment_power/`, `bat_investment_power/`) of older results files
  were ignored by the Generation Mix, Cash Flow and System Metrics capex;
  they are now counted, each with its own unit's `invest_cost`.

- **Technology properties of a build on a network with fewer buses than
  nodes.** When the master's build of a candidate technology was laid out
  on the buses for the dispatch, the technology's per-node properties (fuel
  and maintenance costs, efficiencies, ramp limits, ...) were read by
  position whenever the node list was at least as long as the bus list (a
  network with as many or fewer buses than nodes, such as a reduced network
  that dropped the buses of some nodes): a bus got another node's value,
  possibly another system's padding zero. Each bus now gets its own node's
  value.

- **UC charts of the second and later systems were empty.** In a
  multi-system run, the UC Hourly Dispatch, Load Shedding & Curtailment, Net
  Load Duration, Ramp Distribution, Storage SOC, Marginal Technology and LMP
  by Node charts, and the dashboard's UC overview, cut the system's nodes
  out of data that was already this system's alone. Every system but the
  first showed no generation, demand, storage or prices (the LMP chart
  failed). They now read the system's data once. The per-unit on/off status
  of a system is now limited to its own units and nodes like its
  generation.

- **Marginal Technology chart: unit capacity.** A unit counted as running
  below its capacity (and so as a candidate to set the price) against the
  mean of its per-node rating, which in a merged system is diluted by the
  other systems' zero entries. It now uses the unit's MW in service over the
  system's nodes.

- **Financial analysis: capacity payments.** The capacity payment
  (`capacity_payment`, $/MW·yr) was paid on the first node's configured
  `rated_power` of each generator (nothing for a unit at another node), the
  same every year, without the master's builds or retirements. It is now
  paid on each year's generator MW in service over all nodes.

- **Master capacities on a bus-level master with as many buses as
  nodes.** The dispatch read the master's capacities (existing units,
  builds, battery life extension) per node whenever the array was as long
  as the node list. A master solved on the buses of a network that has as
  many buses as nodes, without being one bus per node, had its per-bus
  capacities placed on the wrong nodes. The runner now decides from the
  master's network whether its results are per bus or per node.

- **A failed re-solve no longer stops the run.** When the master re-solve
  after an NPV retirement round was not optimal (retiring the units made it
  infeasible, for instance through the hard curtailment limit), the run
  aborted with "Master problem failed". The round is now undone: the last
  optimal plan and the retirements made up to it are kept, a warning names
  the units of the undone round and the solver status, the iteration stops
  and the run continues, in every master mode (myopic years and MGA
  included); the `npv_retirements` group lists only the retirements applied.
  `solve_with_npv_iteration` does the same and names the units and status
  in its warning.

- **Demand at a node without a load bus is reported as unserved.** A node
  with demand and no `load` or `mixed` bus (no bus at all, or only
  `connection` buses) has its demand in no power balance. It was dropped
  silently: the HDF5 file showed its demand with `loss_load` 0, and the
  summary loss of load left it out (22.4 GWh at one node of a case). That
  demand now appears as load shedding at the node (`loss_load`,
  `YearResults.load_shed` and `load_shed_array`) and in `load_shedding_cost`
  and the objective at `LOSS_OF_LOAD` per MWh. The warning that lists such
  nodes is logged once per run instead of once per window.

- **The window balance in the debug log is an energy balance.** It added
  the static and dynamic reserve to the demand side and left out the
  transmission losses, so it reported gaps of up to 3.5 %. It now compares
  the energy of the committed steps (MWh): generation, battery discharge,
  V2G, load shedding and rooftop against demand, battery charge, EV
  charging, electrolyzers, pumping and transmission losses, and prints the
  losses separately. The dispatch result's `total_losses` now holds the
  losses of the DC loss model (it was always 0).

- **"Dropping solver option" warnings are logged once per run.** An option
  that does not apply to the selected solver or LP method was reported again
  for every rolling window (three options: 627 lines for one year).

- **Merged generators no longer add up their per-MW parameters.** Every
  Studio merge of generators (equipment aggregation of simplification level
  1 and 2, the Validate dialog's infrastructure and small-generator merges)
  summed `min_power`, `ramp_up`, `ramp_down` and `inertia`, and some of them
  `decommissioning_cost`: four gas units at `min_power` 0.4 became one at
  1.6, and ramps of 21 appeared. These are fractions of rated power, H in
  seconds and $/MW, so they are now averaged with rated power as the weight,
  like the efficiencies and costs already were; a ramp of 0 (no limit)
  counts as a full rating per hour, the droop is the parallel equivalent and
  min up/down times, governor constant and risk derating are averaged too.
  The start-up cost ($ per start) still adds up. Battery merges average
  ramps, inertia, decommissioning and cycling cost the same way; the
  aggregate battery used to take the defaults or the largest unit's values
  for them. Projects saved earlier keep their summed values until the units
  are edited; the loader clamps `min_power` above 1.

- **A Renewable unit burning a priced fuel pays for it.** The loader linked
  `fuel_cost` from the `fuels` block only for non-renewable generators, so a
  `Renewable` biomass unit whose fuel had a price (`Biomass` at 40 $/kTon in
  one case) ran for free. Any generator whose fuel has a price now gets the
  fuel cost, and the biomass non-fuel O&M adder; Sun, Wind and Water have no
  fuel entry or a price of 0 and stay free, without the "no valid fuel"
  warning.

- **The non-fuel O&M adder recognises the Studio's fuel names.** The adder
  was looked up by the exact fuel key `Gas`, so gas units of a Studio
  project (fuel `Natural_gas`) got none while fuel oil and diesel units got
  theirs, and gas looked 60 $/MWh cheaper than it is. The fuel's key and its
  `name` are now compared ignoring case, spaces, `_` and `-`, with aliases
  (gas: `Natural_gas`, `NG`, `LNG`; fuel oil: `Oil`, `HFO`, `Crude`;
  diesel: `Gasoil`). The values and the rules that skip the adder are
  unchanged; each unit that receives it is still named in the log (INFO).

- **Lines without a reactance get the one of their length, not 0.01 p.u.**
  The Grid Builder measured a line's length only when OSM tagged its
  voltage, so an untagged line whose voltage was inferred from its
  neighbours got a voltage and a rating but no impedance (and the impedance
  of a multi-circuit inferred line was not divided over its circuits). The
  node-level reduction then left such lines out of each node pair's parallel
  combination and gave a pair where no line had a reactance 0.01 p.u.
  whatever its length: 124 of the 266 branches of one case, 9 to 150 km
  long. Lines are now always measured, and every parallel, series and
  equivalent-branch combination derives a missing R, X and B from the line's
  length (else the distance between its end buses) and voltage (else the
  higher of its end buses), with the standard line type of that voltage or
  the line's own `reactance_per_km`, on `ac_power_flow.base_mva`.

- **Multi-circuit lines no longer carry n² times their rating.** The Grid
  Builder writes a line of n circuits with its total rating and its total
  impedance (one circuit's divided by n), but the dispatch then multiplied
  the capacity by `num_circuits` and divided the reactance and resistance by
  it once more: a double-circuit OSM line carried four times its rating at a
  quarter of its reactance, and drew too large a share of the flow. The
  master's adequacy and node links, the Studio's results and the contingency
  tools already read the whole-line values, so the master and the dispatch
  also disagreed on these lines. The network reduction left a merged line's
  circuit count at the sum of its members while its reactance was already
  the parallel equivalent, which divided it again.

- **Built capacity holds reserve in the master.** The capacity the master
  builds from reservable, non-renewable technologies and reservable battery
  technologies did not count towards the reserve headroom of its
  representative days, so a plan whose firm capacity was all new paid the
  reserve shortfall in every day, although the dispatch, where those units
  are existing units, held the reserve. The master (monolithic, TSAM,
  stochastic and Benders, whose cuts now carry the value of that headroom)
  now adds `availability × capacity built − output` for each such
  technology and `availability × power built − discharge + charge` for each
  such battery technology, and their share of the dynamic reserve, as the
  dispatch does for the units they become. An existing generator's headroom
  in the master is now its capacity in service × availability − output, as
  in the dispatch (the availability was left out). The capacity-adequacy
  constraint (`reserve_margin`) already counted the battery power built.

- **The Grid Builder built 60 Hz regions at 50 Hz.** GridFinder lines and
  WRI/GEM plants carry no frequency but were given 50 Hz, so their endpoint
  buses were created at 50 Hz. On a sparsely mapped 60 Hz grid they
  outnumbered the 60 Hz substations, and the frequency-consistency step then
  set the whole network (buses, lines, generators) to 50 Hz. Elements
  without a frequency tag now take the mains frequency of their location,
  and the consistency step also aligns AC lines with their area.

- **Bridge lines had no length or impedance.** The bus-to-bus bridge lines
  `iterative_auto_connect` adds for components without equipment carried
  no length, no R/X/B and 50 Hz. They now get the distance between their
  end buses, the impedance of the standard line type of their voltage on
  the system base (like every other built line), and the frequency of the
  main-network bus they connect to.

- **Start-ups and status of solar, wind and run-of-river units were
  arbitrary.** Unit commitment created `gen_status` and `gen_startup` for
  every generator, but the constraints only bound the committed ones: a PV
  or wind unit's start-up variable was free and cost nothing, so the solver
  left any value there (a unit commitment of 720 h: 25,200 start-ups for the
  PV fleet, 720 for each wind and hydro unit, 3,600 for the sugar mills).
  These units now get no status or start-up variables; the results arrays
  hold 0 for them, and the HDF5 file has no `gen_status` / `gen_startup`
  dataset for a generator that is a variable renewable at all its nodes (the
  dashboard, commitment heatmap, dispatch stack and single-line diagram
  already treat a generator without one as online whenever it generates).

- **The master ignored the availability of non-renewable technologies.**
  The monolithic master and the Benders subproblems capped a non-renewable
  technology's output at its built capacity × 1, while the generator it
  becomes in the dispatch is capped by the technology's availability
  profile (derates, scheduled outages), as the reserve headroom already
  was. Every technology's output is now capped by its availability in each
  representative-day step (1 without a profile), so the master no longer
  plans on energy the dispatch does not have.

- **False "extending its life is free" warning.** The life-extension cost
  check tested `invest_cost` at every node, including nodes where the unit
  has no capacity (where it is 0), so a unit priced at every node it
  occupies still warned that its life extension was free when no technology
  shared its fuel (every plant of one case). Only the nodes with capacity
  are checked now, for generators and batteries. Costs were not affected.

- **The Grid Builder gave 50 Hz countries 60 Hz.** The mains-frequency
  lookup used wide bounding boxes: the South America box also covered
  Argentina, Uruguay, Paraguay, Bolivia and Chile, the Saudi Arabia box
  Kuwait, Bahrain, Qatar, the UAE, Jordan and Yemen, the Liberia box parts of
  Guinea, Sierra Leone and Côte d'Ivoire, and the North America box western
  Greenland, so their buses were built at 60 Hz (Buenos Aires, Kuwait City).
  The lookup now uses coarse country outlines that follow the borders with
  50 Hz neighbours, with 50 Hz exceptions checked first (Greenland, Jamaica,
  most of the Lesser Antilles, Curaçao and Bonaire, French Guiana, Bahrain).
  Okinawa, Kinmen, Matsu, the Galápagos, southern Chiapas, the US Pacific
  territories and French Polynesia, which fell outside every box, are now
  60 Hz.

- **Grid Builder impedances ignored the system base.** Lines it built, lines
  whose voltage it inferred, island reconnection lines and the transformers
  it created (substation banks, generator step-ups, co-located voltage
  levels, OSM transformers, parameter inference) had their per-unit
  impedance computed on 100 MVA whatever `ac_power_flow.base_mva` was. They
  now use the system base, like the validation's line impedances.

- **Bridge lines joined two voltage levels with no transformer.** The
  bus-to-bus bridge that `iterative_auto_connect` adds for an isolated
  component without equipment ran at the higher of the two bus voltages,
  straight from a 110 kV island bus to a 220 kV main bus. It now runs at the
  island's voltage; when the nearest main bus is at another level (more than
  10 % apart), it ends at a new bus beside that bus, joined to it by a
  transformer, as the equipment chains do.

- **SLD line flows on parallel lines.** In results mode every line between
  two nodes showed the node pair's whole flow, counted in one direction
  only, over that line's own capacity, so parallel lines showed the same
  flow and wrong loadings. The net flow of the pair is now shared among its
  lines by susceptance (1/X) when they all have a reactance, otherwise by
  capacity, and each line's loading is its share over its own capacity.

- **Parallel lines are summed in the flow between two buses.** When several
  lines (or transformers) joined the same two buses, the `power_flow` result
  kept only the first line's flow. Everything built on it undercounted the
  others: the HDF5 node `power_flow` dataset, the single-line diagram, the
  import/export charts, the dashboard and the inter-system
  `power_flow/{A}_to_{B}` flows. The pair flow is now the sum of every line
  between the two buses. A custom constraint on `power_flow` also saw only
  the first line. It now covers all of them, and the pair may be given in
  either direction (`[2, 1, h]` is minus `[1, 2, h]`). A pair with no line
  between it is now a clear error, not a `KeyError`. The per-line flows are
  unchanged.

- **The impedance of small transformers depends on their rating and the
  system base.** The Grid Builder gave every transformer under 100 MVA a
  flat 0.06 p.u. (below 10 MVA) or 0.10 p.u., whatever its rating and
  `ac_power_flow.base_mva`, and capped larger units at 0.14 p.u. Every size
  is now referred to the system base as z_own × S_base / S_rated, with a
  typical z_own of 6 % below 10 MVA and 10 % from 10 MVA up, and a floor of
  0.005 p.u. A small transformer therefore couples its buses as weakly as it
  physically does: a 5 MVA unit is 1.2 p.u. on a 100 MVA base, where it
  used to be 0.06. The transformer form accepted only 0 to 1 p.u. and cut
  such values to 1.0. It now accepts up to 1000 p.u.

- Candidate technologies burning a priced fuel now pay for it. The loader
  computed `fuel_cost` from the `fuels` block (`price_base / energy_content
  / eff_at_rated`) only for generators, so a technology such as `fuel:
  Fuel_oil` without an explicit `fuel_cost` kept a fuel cost of 0: the
  master built it as free generation and the dispatch ran the built units at
  no fuel cost (on one case, 2,538 MW of fuel-oil engines produced 20.7 TWh
  for 21.6 M$ of fuel a year instead of about 1.8 G$). Technologies now get
  the same link per node (an explicit `fuel_cost` wins; Sun, Wind and Water
  stay free; a priced fuel such as biomass is paid by a `Renewable`
  technology too). The non-fuel O&M adder of generators is not applied to
  technologies, since it stands in for capital cost they pay through
  `invest_cost`. A `Non-renewable` technology left with no fuel cost and no
  offer curve is named in a warning.
- The dispatch no longer logs "Virtual gen …: NO availability matched for
  file=None" as a warning in every window for each unit built from a
  technology without an availability profile (1,045 times in a 5-year run).
  Such a unit is available at full capacity, which is normal for thermal
  plant; a renewable technology without a profile is still reported once per
  run. The per-window "Virtual gen" summary line moved from INFO to DEBUG.

- **Myopic masters were infeasible after a year that reached a high RE
  share.** Since the achieved RE share was reported, each myopic year's
  increment bounds started from the share the year before had reached, which
  can pass 100 % when renewables also charge storage or cover losses. The
  credited share is capped at 1, so the minimum increment asked for more
  than 100 % and every later master was infeasible in presolve (a 25-year
  run: 107 % in 2027, then `INFEASIBLE_OR_UNBOUNDED` from 2028 on, each year
  logged and skipped). The ratchet also forced overbuilding before that: the
  2026 master built 9.9 GW of renewables to add one point of share. Each
  myopic year's bounds now start where the perfect-foresight chain stands
  the year before (initial share plus one minimum step per year), so a
  one-year master gets the bounds perfect foresight places on its year.
- **The RE increment bounds no longer make a master infeasible.** The
  minimum increment chained the credited share from the initial one, so a
  high initial share or a long horizon (initial share + years × minimum
  step above 100 %) made the perfect-foresight master infeasible too. The
  minimum step now stops at 100 %: once the share reaches it, it only has to
  stay there. The RE target path is also capped at 100 % (the minimum step
  could push it above).

- **The maximum annual RE increment caps the renewable share the plan
  actually reaches.** `max_annual_increment` bounded the yearly change of a
  *credited* share that the master could set as low as it liked (it only had
  to stay below renewable energy plus shortfall), so it never limited the
  renewable energy: a myopic run went from a 5 % share to 89 % in its first
  year, and perfect foresight did the same. The master now caps the actual
  share of each system and year (renewable energy used, after curtailment,
  over demand, as the master weights the representative days or TSAM
  periods): at most `max_annual_increment` above the previous year's actual
  share, year 1 above the initial share. A system at 5 % with the default
  0.10 reaches at most 15 % in year 1 and 25 % in year 2, and a year that
  grows less lowers the next year's cap. Renewable energy above the cap
  costs the value of lost load (`loss_of_load`) per MWh, so the master
  curtails or runs other units instead of building more renewables; the
  slack only keeps the model feasible when existing renewables must produce
  more than the cap allows (the curtailment limit keeps them running), and
  the diagnostics report it as `re_max_increment_s*_y*`. The cap holds in
  perfect foresight, TSAM, MGA, per scenario in the stochastic master (each
  over its own previous year), and in Benders, where the master now sets
  each representative day's renewable energy and the subproblems match it.
  In myopic mode each year's cap is measured from the share the previous
  year achieved (clamped to 100 %); the `min_annual_increment` floor still
  follows the perfect-foresight path, its shortfall priced at
  `FRE_penetration_loss` per MWh as before. That myopic master now goes 5.2
  % → 15.2 % → 25.2 % → 35.2 % over 2025-2027, each year within its 2.147 G$
  investment budget.

- **Gurobi `Crossover` and `BarConvTol` were silently dropped.** The
  method-specific option filter compared the method's label with the value
  the Studio saves (`Method: 2`), so it never matched: `Crossover` and
  `BarConvTol` were dropped ("not currently selected") even with barrier
  selected, and with `Method: -1` (automatic) too. Gurobi, CPLEX and Xpress
  accept every parameter and their automatic method can run barrier, so an
  option is now passed under the automatic method when it applies to it
  (Gurobi `crossover`, `bar_conv_tol`, `iteration_limit`; CPLEX
  `barrier_conv_tol` and the simplex tolerances; Xpress `BARGAPSTOP`), and
  dropped only when another method is selected. HiGHS keeps the strict rule
  (an explicit method is required). With Gurobi `Method` automatic and
  `Crossover` off, the log recommends `method: barrier` once per run: on an
  LP the concurrent optimizer splits the threads between barrier and
  simplex.

- **A dispatch stopped at a limit with an infeasible point was accepted.**
  The check for a feasible incumbent looked for the text `FEASIBLE_POINT`,
  which `INFEASIBLE_POINT` also contains: a window stopped at an iteration
  limit with an infeasible primal point was taken as solved. Only a
  feasible point is accepted now.

- **A small battery build no longer makes the next myopic year infeasible.**
  The myopic runner carried each year's builds to the later years only when
  they exceeded 0.1 MW or 0.1 MWh, each value on its own. A battery the
  master built with 0.09 MW and 0.18 MWh reached the next year with its
  energy and no power; its minimum-cycling constraint then asked for charge
  that a zero charge limit forbade, and every dispatch window of that year
  was infeasible (a myopic run, year 2026). Every build above solver noise
  (10⁻⁶ MW or MWh) is now kept whole, in the myopic carry-over, in the
  perfect-foresight investments and in the dispatch's investment units, so
  the dispatch and the later years see the capacity the master paid for. The
  reported investments therefore also list builds below 0.1 MW.

- **Battery constraints can no longer make a dispatch window infeasible
  when the battery cannot charge.** A battery with energy but no charge or
  discharge power at a bus now holds no energy there (it cannot move any),
  so no SOC condition applies to it. The minimum cycling
  (`min_cycling_ratio` / `min_cycling_period_days`) is capped at what the
  battery can charge in the window (none during a whole-window outage), and
  a shortfall it cannot avoid (ramp limits) is priced at 10 % of VOLL per
  MWh instead of being infeasible. During steps without charge capability
  (an outage, zero availability) self-discharge may take the SOC below
  `soc_min`; the floor returns as fast as full charging allows. The cyclic
  end-of-horizon band (`cyclic_end_soc`) asks at most for the SOC that full
  charging can reach. Each of these used to make the window infeasible for a
  battery that could not charge. A battery that can charge behaves as before.

- **ESFEX no longer deletes its Julia `Manifest.toml`.** Any error while
  loading the ESFEX Julia module, even a syntax error in one of its `.jl`
  files, was treated as "dependencies missing": ESFEX ran `Pkg.instantiate()`
  and, if that failed, deleted `Manifest.toml` and re-resolved the project,
  silently installing other package versions (with juliacall's Julia this
  could leave HiGHS failing in every solve). Now only a missing or
  uninstalled package triggers a repair. The Manifest is backed up to
  `Manifest.toml.bak-<timestamp>` first (removed again if it does not
  change), `Pkg.instantiate()` installs the recorded versions, every step is
  logged as a warning, and if `Pkg.instantiate()` fails ESFEX stops with an
  error instead of re-resolving. Set the new environment variable
  `ESFEX_JULIA_RESOLVE=1` to allow `Pkg.resolve()`. Any other load error is
  reported with the file and line that failed, and the Julia environment is
  left untouched.

- **Renewable energy above the RE growth cap is curtailed, not charged at
  the value of lost load.** When a system's existing renewables alone would
  pass the cap (`MAX_ANNUAL_INCREMENT` over last year's share) and the
  curtailment limit (`max_curtailment_ratio`) kept them running, the excess
  went to the cap's slack at VOLL: three years of a myopic run cost 8.3–10.9
  G$ instead of about 2 G$, for some 1.2 TWh above the cap. The excess is
  now curtailed: it does not count toward the share, pays `curtailment_cost`
  per MWh like any curtailment, and curtailing the existing variable
  renewables down to the cap is exempt from the curtailment limit. Building
  renewables above the cap still does not pay, since only the existing units
  are exempt and the new units' energy would be lost. The same holds in the
  monolithic, TSAM, stochastic, Benders and myopic masters; the VOLL slack
  remains only for renewable output that cannot be curtailed (a reservoir's
  minimum release, say). The dispatch has no growth cap and is unchanged.

- **Benders decomposition converges on large cases.** On a large development
  case the lower bound stayed at the investment cost while the upper bound
  was hundreds of times larger (25 years: gap 99.89 % after four iterations
  of 24–36 minutes; θ was 0 in every iteration). Three causes, all fixed;
  the optimum is unchanged:
  - Each representative day was its own subproblem, and the master shared
    each year's RE target, growth cap and CO2 budget out among the days, a
    deviation either way priced at the value of lost load. The master moved
    those shares from day to day at no cost of its own and every cut was met
    with θ = 0. Benders now solves one LP per year with all its
    representative days and the year's CO2 budget, RE target and growth cap
    inside it, as in the monolithic master, and adds one cut per year. With
    a growth cap the master keeps each year's actual RE share, which the
    next year's cap is measured from; the year must reach it (a shortfall
    costs the value of lost load), so the cap is never looser than the
    monolithic one.
  - θ had no lower bound but 0, so the master moved capacity that cost it
    nothing (a battery it had already paid for) to wherever the latest cut
    promised the most, one iteration after another. Each year's θ is now at
    least the cost of a copper-plate relaxation of that year built into the
    master (pooled units, one store per system, load shed at the value of
    lost load, the year's RE target and growth cap); the cuts only add what
    it leaves out, mainly the network.
  - At a bus with no battery the subproblem's duals could value battery
    power alone at the value of lost load in every hour. The subproblems now
    see a sliver (10⁻⁴ MW) of each battery technology wherever one can be
    built, so their duals price power and energy as a battery can use them.

  That case reduced to three years: gap 98.72 % after eight iterations
  before, 0.86 % after 25 now (lower bound 829 → 6260 M$, upper bound 65 332
  → 6 315 M$).
- **Benders subproblems use the configured solver.** They always ran on
  single-threaded HiGHS, also when `solver.name` was Gurobi (12–17 s per day
  of one case). They now use the configured solver with its threads and
  options (HiGHS still single-threaded): a three-year iteration of that case
  takes about 40 s with Gurobi. Failing subproblem LPs written with
  `ESFEX_BENDERS_DEBUG_LP=1` are now named
  `benders_sp_failed_y<y>_iter<i>.lp`.
- **Representative days stand for the year over the days actually
  selected.** When fewer days could be selected than
  `representative_days` asks (a `min_day_separation` that leaves no more, or
  under a year of data), each day still stood for 1/`representative_days`
  of the year, so every cost and energy of the master (monolithic,
  stochastic, myopic, Benders) was underweighted: three days asked 200 days
  apart gave two, and the year's operating cost was a third short. Each day
  now stands for the year's days over the days selected, and the log warns
  when fewer than asked could be selected.

- **Benders no longer stalls on years that break the curtailment limit.** On
  a 25-year development case the gap stayed at 93 % after four iterations:
  from the second iteration more years broke the 5 % curtailment limit each
  time (iteration 3: every year shown), such a year only gave a feasibility
  cut, its θ got no new optimality cut, the lower bound stopped moving and
  no iteration gave an upper bound. Those years also counted 0 in the logged
  `total_ops`, which therefore fell from one iteration to the next. Four
  changes; the optimum is unchanged:
  - The year subproblems are solved with the curtailment limit priced at
    the value of lost load per MWh above it. That LP never costs more than
    the one with a hard limit, so its cut bounds the year at every plan: a
    year that cannot meet the limit now adds this cut as well as the
    feasibility cut, and counts at its priced cost in `total_ops`. A year
    whose priced LP broke the limit although it can meet it (meeting it
    costs more than the value of lost load there) is solved again with the
    hard limit and counts as within it. Only iterations with every year
    within the limit give an upper bound, as before.
  - The master's copper-plate bound on each year's operating cost holds each
    day's curtailment limit, and, where the subproblems cannot draw more
    power than their line losses, no supply above the load: it curtailed for
    free whatever renewable capacity the master built. (In a case whose
    lossy lines can lose more power than the load, the second part does not
    bind and the cuts carry the limit.)
  - In-out stabilisation: while the gap is above 1 %, the subproblems are
    solved halfway between the master's plan and the previous point, as
    the cuts price capacity and RE shares at the value of lost load and the
    master's plan swung between extremes. At the master's plan after an
    iteration that did not raise the lower bound, with integer master
    variables, and once more to confirm a converged halfway point.
  - Each iteration logs how many years met the limit, each year that did
    not and by how much (curtailment against the limit, GWh/year), and
    the operating cost by term (generators, load shed, RE target
    shortfall, RE share below the master's, curtailment above the
    limit, …); at DEBUG each year's θ, cost and terms, and what the master
    builds each year (MW per technology, capital against the budget and
    its slack, RE shares). The per-year lines of the first three iterations
    at INFO are gone.

  That case reduced to eight years (5 days, Gurobi): after six iterations
  the gap was 32.7 % before (iterations 2–5 had years beyond the limit and
  gave no upper bound) and is 19.6 % now; after 15 it is 2.3 % (lower bound
  13 719 M$, upper bound 14 046 M$; it was 30 872 M$ for the first five
  iterations). Most of the cost of the early plans was load shed and RE
  shares the master asked for and the network could not deliver, both at the
  value of lost load; the plan now builds engines and has none.

- **Lines no longer lose energy they do not carry.** The PWL (and linear)
  loss model of the DC power flow let a line carry flow in both directions
  at once, and fill its steep segments before its flat ones, so the loss
  could exceed the loss of the line's net flow by up to twice its full-flow
  loss. Whenever discarding energy paid (curtailment costs
  `curtailment_cost`, a curtailment limit or an RE target that counts
  renewable output binds), the solver did exactly that: surplus renewable
  energy disappeared as "line losses" instead of being curtailed, escaping
  the curtailment cost and `max_curtailment_ratio`. On a 25-year myopic run
  the dispatch "lost" 1.0 TWh in 2030 (4 % of demand) and 9.3 TWh in 2049
  (32 %), with curtailment at 0, and generation reached 38 TWh for 29 TWh of
  demand. Every solve of a model with line losses (the dispatch, the master
  problem, the Benders subproblems, MGA) is now repaired: at each step where
  some line loses more than the PWL loss of its net flow, every lossy line
  of that step is held in its flow direction with a loss linear in the flow
  (the PWL secant at that flow, updated until it is within 2 % of the PWL
  loss) and the model is solved again (at most 8 rounds). Steps without such
  losses keep the PWL model. The surplus is now curtailed, at its cost and
  within its limits, and reported as curtailment. One week of unit
  commitment with 7.3 GW of PV: before, 45.5 GWh "lost" on the lines (12 %
  of demand) and no curtailment; now 7.2 GWh of losses (1.9 %) and 38.5 GWh
  curtailed. The model stays an LP (or the MIP it was); a solve with surplus
  energy costs one or a few more solves. If the repaired model has no
  solution (losing energy on the lines was the only way to balance it), the
  PWL solution is kept and a warning is logged. See *DC Power Flow → Exact
  losses* in the formulation docs.

- **The master applies scheduled generator and battery outages.** The
  `outage_schedule` windows of existing generators (per node or the whole
  unit) and batteries (whole unit) reached only the dispatch; every master
  now applies them on the representative days or TSAM periods it models,
  with the dispatch's rules (horizon hours from 1 January of the first
  planning year, recurring windows every year, a step partly inside a window
  derated in proportion), also in the capacity-adequacy credit at the peak
  and in the existing renewables' energy behind the growth cap's curtailment
  exemption. On one 2025 case a PV fleet of 729 MW is out until each park is
  commissioned (0.58 TWh in the year instead of 1.18 TWh) and another unit
  from hour 5112; the master counted the full year, so its 2025 RE share
  (15.0 %) was well above the dispatch's (12.1 %). With the outages, the
  2025 starting share falls from 5.2 % to 3.6 % and the one-year 2025
  master's RE share from 14.7 % to 11.1 % (14.8 % before this release,
  measured on demand).
- **Benders: the operating bound is valid with linked systems.** The
  copper-plate bound on each year's operating cost balanced every system
  on its own, so a system that imports power over a line or converter in
  the subproblem had to shed load in the bound, and the lower bound could
  pass the year's real cost (two linked systems, one without units: a first
  bound of 4.4·10⁶ M$ against an optimum of 1.1·10⁴ M$). Systems linked by
  a line or converter now share one balance per step. A lossless line
  between two systems also left their supply capped at their own load in
  the bound; it no longer does.

- **Benders no longer flags a year a few MWh above its curtailment limit.**
  A year counted as breaking its limit for any slack above 1e-6, so solver
  tolerances made years "break" it by "0.0 GWh/yr" (the year 2046 of one
  run), each with a feasibility cut and no upper bound. A year is now within
  a system's limit when it curtails at most 1e-3 MWh/year + 1e-6 × the
  system's renewable generation of the year above it; such a year is solved
  with its slacks held at that least violation, and the master's operating
  bound allows the same tolerance.

- **Benders' operating bound counts each lossy line's loss once.** The bound
  let a system's supply exceed its load by what its lossy lines lose with
  both flow directions at full flow. Since lines lose no more than the PWL
  loss of their net flow, it is the full-flow loss in one direction: half
  the room, so the bound curtails less for free.

- **Studio equivalent branches lose what their lines lose.** The level-2
  Grid Builder reduction (one bus per node) joins two nodes by one branch
  standing for all the lines and transformers between them. Its resistance
  was `1/R = Σ 1/R_i` over the lines that had one, so one lossy line beside
  lossless ones set the branch's R and the branch could lose far more than
  its lines; transformers entered with R = 0; a line with neither a length
  nor end-bus coordinates added its capacity but no admittance; and the
  branch was labelled with the higher node-bus voltage and one circuit. The
  branch now combines the same set of branches for every value: capacity
  summed, `1/X = Σ 1/X_i`, the loss-equivalent `R = X² Σ R_i/X_i²` (the
  losses of the lines at the DC flow split), B summed. A line with a
  reactance but no resistance gets the R/X of the standard line type of its
  voltage, a transformer the R of its `losses_fraction`, and a line with no
  length spans the distance between the two node buses. The branch carries
  the voltage and the total circuits of its lines. Level-1 merges of
  parallel lines use the same R rule. Rebuild a reduced network in the
  Studio to get the new values; saved cases are unchanged.

- **Repaired loss re-solves no longer fall back to simplex.** After the loss
  repair changes a model, Gurobi (and CPLEX) restarted it from the previous
  basis with dual/primal simplex whatever `Method` said: with the default
  `Method -1` / `Crossover -1` a myopic master whose first solve took 2.5
  minutes ran its re-solve for 47+ minutes. The repair's re-solves now
  ignore the previous basis (Gurobi `LPWarmStart = 0`, CPLEX
  `CPXPARAM_Advance = 0`, set back afterwards) unless the method is simplex,
  so they use the first solve's method. A linearised line-step also carries
  its flow on one segment instead of N identical copies, and a round that
  would only update the linearised loss slopes is skipped when those losses
  together miss the PWL losses of their flows by at most 0.1 % of all line
  losses. On a one-year master with a high-RE fleet (515k rows, 56
  over-losing steps), Gurobi `Method -1` / `Crossover -1`: the first
  re-solve ran 20+ minutes (killed) and now each re-solve takes 1–1.5
  minutes (all four solves 15 minutes, 11 of them the unchanged first
  solve); `Method 2` / `Crossover 0`: 8 solves in 164 s before, 5 solves in
  112 s now, same objective (within 1e-6).

- **The master's solution summary reaches the log.** The adapter called
  `log_solution_summary` and dropped the string it returns, so the RE
  target, the investments, the retirements and the cost breakdown per year
  never appeared anywhere. It is now logged at debug level: always in the
  run's log file, and on the console with `--verbose`.

- **Benders upper bound no longer stalls on the curtailment limit.** The
  in-out stabilisation solved the subproblems between the master's plan and
  a core point that moved to every point solved, also one that broke the
  annual curtailment limit. From then on a plan within the limit could give
  a point above it, and no upper bound: A 25-year run held its bound from
  iteration 10 to 35 at a 19.6 % gap while its plans, with the excess priced
  at the value of lost load, were within about 3 % of the lower bound. The
  core now moves only to points that meet the limits (and the subproblems
  are solved at the master's plan until one does).
- **A Benders master that reaches its 600 s limit is solved again.** A
  master stopped without a plan ended the run (iteration 36 of one run: 27
  million nonzeros); it is now solved again, and so are the later ones, with
  `solver.time_limit`.
- **Benders returns its best plan instead of aborting.** The best
  iteration's plan is extracted by fixing the master to it; a later
  feasibility cut, or the solver's tolerances on a fixed plan, made that
  master infeasible and the run aborted after 13 hours with no plan. The
  feasibility cuts are now dropped and the plan held within 1e-6 if it does
  not solve, and a master without a plan raises a clear error.

- **Line losses are not repaired from a solve that is not optimal.** The
  repair of the PWL line losses re-solved the whole model from any solve
  with values: A 25-year monolithic master on HiGHS ended "no progress"
  after 12.8 hours (relative primal-dual objective gap 1.0) and its repair
  started a second solve as long from that point. Such a solve is now
  returned as it is, with a warning, for the caller to handle; a repaired
  re-solve that is not optimal falls back to the PWL solve, as one without a
  solution did.

- **Weather availability was in UTC while demand was in local time.** The
  availability generator, the Grid Builder and the Solar PV / Wind workflows
  saved weather-derived capacity factors on the hour index of the weather
  download, which is UTC (Open-Meteo, ERA5) or local solar time (NASA
  POWER's default), while the Grid Builder demand forecast is in each node's
  local civil time. In a case at UTC-5 PV peaked at hour 17 (solar noon in
  UTC) against a demand whose hour 12 is local noon: the dispatch saw sun at
  23 h local and none in the morning, and shed load from 9 to 13 h. Both are
  now saved on the model clock: weather series are shifted from UTC (NASA
  POWER from the offset of the 15° longitude band), and the demand forecast
  is converted from each node's own time zone, daylight saving time included
  (the hour skipped in spring is dropped, the hour repeated in autumn is
  used twice). The year wraps: the last hours read the first ones. Cases
  generated before this release keep their series as they are; regenerate
  the availability (or the demand) to put them on one clock.

- **The Grid Builder's demand forecast pairs each local hour with that
  hour's temperature.** The demand models read local hours (hour of day, day
  of week, month, holidays), but the base-year ERA5 temperature came from
  Open-Meteo in UTC and was used row by row: in a country at UTC-5 the
  temperature given to local hour h was that of local h-5, so the day's
  warmest hours fell in the evening. Each node now gets the temperature on
  its own local civil time (its time zone from its coordinates, with
  daylight saving time), so nodes in different time zones each get theirs,
  and a leap weather year drops 29 February instead of 31 December. This
  temperature is used when CMIP6 climate is unavailable (and by the fallback
  engines); the CMIP6 hourly curve was already on local hours. With the
  shipped density model, that country's forecast on this path moves load
  from the evening to the middle of the day (about +10 % of the system load
  around noon and -5 % late in the evening on the average day), its daily
  peak comes an hour earlier and its yearly peak drops by about 1 %; the
  yearly energy changes by 0.1 %. The ERA5 fallback of the global demand
  projector does the same; its cache files have a new name
  (`era5_local_*.npy`), so old ones (UTC) are not reused.

- **The demand training dataset is on one clock.** `esfex
  build-demand-dataset` labelled every Parquet file UTC, but its sources
  deliver demand on different clocks (OPSD and EIA in UTC, ENTSO-E and RTE
  counted from Central European midnight, TEPCO, XM, ONS and AEMO WA in local
  time, AEMO NEM in Australian Eastern Standard Time and IESO in Eastern
  Standard Time all year) and the ERA5 temperature came in UTC, while
  training read every row as a local hour. Each file now holds demand and
  temperature on the local civil time of the series' location, with
  time-zone-aware local timestamps; training reads that temperature. Leap
  years drop 29 February everywhere (the temperature and the national demand
  lost 31 December, the zonal demand 29 February: a one-day shift from
  March). Countries such as Turkey, Chile or Mexico now get their ERA5
  temperature (their coordinates were missing), and the national Australian
  series (Western Australia) is placed at Perth instead of Sydney. ERA5
  downloads are cached under new names (`era5_utc_*.npy`); build the dataset
  again before retraining. The shipped models are unchanged until they are
  retrained.

- **`esfex availability_generator generate` takes its default year from
  `date_start`.** Without `--years` it read a `temporal.date_start` that does
  not exist and always generated 2020; it now uses the year of the
  configuration's `date_start`.

- **The Solar PV and Wind workflows drop 29 February from a leap year.** Their
  availability profiles cut a leap year's 8784 hours to the first 8760, so
  31 December was lost and every day from 1 March was one day early. They now
  drop 29 February, like the rest of ESFEX (`year_series_8760`).


- **Demand calendar features in leap years.** Demand and temperature series
  are 8760 hours with 29 February dropped, but the day of week and the
  holidays of the demand models were counted in real days from 1 January:
  in a leap year every hour from 1 March on had the previous day's weekday
  and holidays (a Saturday read as a Friday, 14 July flagged on 15 July),
  and the TFT annual forecast labelled 1 March as 29 February. Every
  calendar feature (hour, day of week, month, holidays and the days to and
  from them) now comes from the real date of each row
  (`esfex.utils.temporal.year_row_dates`), in the training dataset, the
  density and shape models, the TFT and the Grid Builder's archetype
  demand. Non-leap years are unchanged, and the models receive the same
  feature columns.

- **`esfex build-demand-dataset --sources` fetches only the named
  sources.** Only six sources could be switched off: ENTSO-E, RTE, UK,
  Eskom, Turkey, Chile, Argentina, Mexico, Korea, Taiwan and Peru were
  always downloaded, whatever `--sources` said. Every source can now be
  named, and an unknown name is an error (it was ignored).

- **RTE (France) demand with 15-minute data.** The eco2mix consumption was
  averaged in pairs of rows as if it were half-hourly; with 15-minute data
  the year became 17,520 "half-hours" cut to 8760, so the first half-year
  was spread over the whole year at half speed. The hourly means now come
  from the rows' date and hour, whatever the step (15, 30 or 60 minutes,
  empty quarter-hours skipped), and a year missing more than two days is
  rejected. Text tables named `.xls` inside the eco2mix archives are read
  too.

- **Zonal demand with a daylight-saving fall-back.** Aligning a zonal series
  stamped in civil time (ONS Brazil, which had daylight saving time until
  2019) raised an error at the repeated hour of a fall-back. A repeated wall
  hour now keeps its first occurrence and a wall hour skipped at a
  spring-forward holds the hour after it, the convention of the demand
  clock conversion.

- **Batteries count as firm only up to their energy.** The master's capacity
  adequacy constraint counted every battery (existing, life-extended or
  built from a battery technology) at its full power, whatever its duration,
  so a 4-hour battery covered a 13-hour low-renewable night on paper. A
  battery now counts min(power, usable energy / H), usable energy = energy ×
  `max_DoD` × discharge efficiency, linear in the master (a firm-power
  variable per battery technology, bus and year). H is the new
  `master_problem.storage_firm_hours`; by default it is derived from the
  data: the longest stretch without solar on the critical days (13 h in one
  case), or, with no solar profile, the longest stretch whose renewable
  supply stays below demand (4 h with no renewable profile). The log gives
  H. Plans with short batteries now carry more firm capacity or longer
  storage. The Studio's Global Settings has both new fields (Critical Days,
  Storage Firm Hours), and `min_day_separation` stays editable with TSAM
  because it also spaces the critical days.

- **TSAM periods carry the year's renewable energy.** The TSAM periods
  (k-medoids, each weighted by its cluster size) rarely hold the year's sun
  and wind: in one case with 12 periods they had 6 % more PV and 12 % less
  wind than the year, so the master planned on a sunnier, calmer year than
  the dispatch then ran. Once the periods are fixed (the critical days and
  their weights included), every TSAM master (monolithic, stochastic, MGA
  and each annual master of a myopic run) now rescales each renewable
  availability profile it reads (renewable generators and renewable
  candidate technologies, every node, every planning year's block) on the
  periods so their weighted energy equals the year's: each period keeps its
  shape, values are capped at full availability, and the energy a capped
  hour cannot take is spread over the other hours, as the `tsam` library
  does. The critical days are kept as they are (raising their sun and wind
  would remove the shortage they stand for); the other periods carry the
  correction, so the year still matches. Only the master's copy of the
  period hours changes; the dispatch reads the original profiles. The demand
  is not rescaled (its periods stay within 1 % of the year in that case).
  The log gives each profile's ratio before and after the rescaling (1.000
  unless the cap stopped a profile, which a separate line names).
- **The representative-day warning no longer advises TSAM to a TSAM run.**
  "… misrepresent the year by more than 10 % …; use more days or TSAM" was
  printed also when TSAM was in use. With representative days it now
  advises more days (`representative_days`) or TSAM (`use_tsam`). With TSAM
  it is given only for what is still off after the rescaling (the demand,
  or a profile held back by the cap), names it, and advises more TSAM
  periods (`tsam_num_periods`).

- **Myopic master problems no longer end in `NUMERICAL_ERROR` because of
  unbounded line-loss segments.** In the master's representative days and
  TSAM periods every line whose corridor had an investment variable got an
  open last loss segment (no upper bound in either flow direction), even
  when `transference_invest_max` is 0 and the line can never be expanded.
  The flow split `f⁺`/`f⁻` could then grow together without limit: on one
  case (no line may be built) Gurobi's barrier iterates ran to 10⁶ MW on the
  loss segments, the dual residual stalled and the myopic TSAM run stopped
  at 2027 with `NUMERICAL_ERROR` (the rep-day myopic run at 2046). A line is
  now expandable in the master only if its corridor can gain capacity, and
  its last segment then spans the base capacity's last segment plus the most
  MW the corridor can gain by that year (open only when the investment has
  no limit). The same 2027 model solves in 115 barrier iterations instead of
  failing after 228. (Benders' subproblems are unchanged.)

- **A master solve that ends `NUMERICAL_ERROR` is tried once more.** With
  Gurobi, a master (every mode, MGA included; not Benders) whose solve ends
  `NUMERICAL_ERROR` is solved again with the homogeneous barrier
  (`BarHomogeneous = 1`, Gurobi's own advice), with a warning in the log;
  the parameter is set back afterwards. On the failing 2027 master it solves
  in 112 iterations.

- **A failed run no longer reports success.** When the master problem of a
  `development` run found no plan, `esfex run` printed "Master problem
  failed. Aborting." and then "Optimization completed successfully!" and
  exited with code 0, so the Studio and scripts saw a successful run. The run
  now raises `RunAbortedError` (a `RuntimeError`, in `esfex.runner`): the CLI
  prints `Optimization failed: the master problem found no plan …` and exits
  with code 1, and `esfex.run()` raises it. A run in which some operational
  windows of a year failed to solve ends with `Optimization finished with
  errors: operational windows of year(s) … failed to solve` and exit code 1
  too (the other hours' results are saved).

- **Better-conditioned master problems.** The renewable-generation ratio
  that links one year's growth cap to the next (`re_energy_ratio`, RE-2b)
  was a variable defined by the row `demand × ratio == renewable energy`,
  which put the year's demand in MWh (2.3·10⁷ in one case) in the matrix
  next to coefficients of order 1: every master with representative days or
  TSAM periods had a matrix range up to [10⁻⁴, 3·10⁷]. The ratio is now an
  expression of the day variables (no row, no variable); the range of that
  case's masters is [10⁻⁴, 10⁵]. Results are unchanged.

- **Solver noise is no longer carried as capacity.** A barrier solve without
  crossover reports tiny values on capacity it did not mean to build (in one
  case, 10⁻⁶ MW of PV at 128 of 136 buses) and leaves limits it reached at
  e.g. 3·10⁻⁷ MW. Every master now reports a capacity of at most 10⁻³ MW or
  MWh (1 kW) as 0 (`CAPACITY_TOL`: builds, life extension, cumulative
  capacities, transmission, converters, reservoirs, fuel infrastructure),
  the runner ignores builds up to that size (`MIN_BUILD`, was 10⁻⁶) and room
  of at most that much left under an investment limit counts as none. In a
  myopic run those values became existing units of the next year (the year
  2027 of that case: 158 000 rows like `gen ≤ 1.8·10⁻⁹`, battery bounds of
  10⁻⁶ MWh, investment bounds of 3·10⁻⁷ MW; bounds and right-hand sides now
  start at 1 and 10⁻⁴), and the models grew every year.

- **A master whose barrier stalls in the loss repair no longer stops a
  myopic run.** On a rep-day myopic run (Gurobi barrier without crossover)
  the 2037 master stopped the run: the third round of the line loss repair,
  which had only updated 50 linearised loss coefficients of an optimal
  second round, ended "Sub-optimal termination" (Gurobi `SUBOPTIMAL`, which
  JuMP reports as `LOCALLY_SOLVED`). The repair took that interior point as
  a solution, read 85 "over-losing" steps off it and repaired them, the
  fourth round stalled too, and the master, which accepts only `OPTIMAL`,
  ended the run after 12 planned years. Now, with Gurobi, every master solve
  that ends `SUBOPTIMAL` is retried once with the homogeneous barrier
  (`BarHomogeneous = 1`), as `NUMERICAL_ERROR` already was, and inside the
  loss repair each solve is retried on its own instead of the whole repair;
  the stalled 2037 round then solves to optimality in 136 iterations and
  finds no over-losing step (the 85 steps were the stalled interior point
  running flow both ways on idle lines). On the rerun, five master solves
  stalled through 2042 (the first solves of 2033 and 2037, repair rounds of
  2036, 2039 and 2042), and the homogeneous barrier solved each to
  optimality, at the cost of one more solve. In a master, a repair round
  whose re-solve is still not optimal (at once with a solver without retry
  parameters) is undone and the model of the round before, whose solve was
  optimal, solved again, with a warning giving how far its losses are from
  the PWL losses of their flows. The dispatch, which accepts a point short
  of optimal, is unchanged.

- **CMIP6 temperature in leap years.** The hourly CMIP6 curve of a leap year
  kept 29 February and lost 31 December, so from 1 March every day read the
  previous day's temperature. It now drops 29 February, like every 8760-h
  year in ESFEX. Open-Meteo CMIP6 downloads are cached under a new name
  (`..._8760.npz`), so the old files are not reused.

- **An enlarged reservoir is used at its full size in the master.** The
  master's reservoir builds raised the level band of each representative day,
  but the day still started (and, being cyclic, ended) at
  `reservoir_initial_level` × the existing capacity, the TSAM boundary levels
  that carry water from one period to the next were bounded by the existing
  capacity, and the head fraction of `reservoir_head_min_factor` measured the
  level from the existing minimum. Water could not be carried across TSAM
  periods in the capacity built, and the master started the day lower than
  the dispatch does with the same reservoir. All of them now use the
  in-service capacity (existing plus built so far). The head fraction's span
  keeps the existing capacity, so the bound stays linear: it is exact at the
  minimum level of an enlarged reservoir and overstates the head above it.
  A master that enlarges a reservoir may build a different amount than
  before (the start level now grows with the reservoir).

- **`fuels.<f>.price_growth_rate` grows the fuel price in every mode.** It
  used to act only on the primary-energy fuel balance: the `fuel_cost` the
  loader derives from the fuels block (and any unit burning a fuel of that
  block) stayed at the first year's price in the dispatch and in every
  master. A generator or candidate technology whose `fuel` is a key of
  `fuels` now pays `fuel_cost` × (1 + rate)^(year − first planning year) in
  the dispatch, the perfect-foresight, TSAM, stochastic and MGA masters and
  each myopic year's master (which grows from the run's first year, not its
  own), and in the LCOE and the unit NPV's years past the horizon. A
  `fuel_cost` of a unit whose fuel is not in `fuels`, and offer curves
  (`fuel_cost_curve`), stay as given. A stochastic scenario's
  `fuel_price_growth` multiplies the grown price (each growth counted once).
  Benders subproblems still charge the first year's price.

- **Grid Builder: a line whose rating parameter inference raises keeps a
  matching impedance.** Inference raised a line's `capacity_mw` to the flow
  it must carry (up to the SIL of its voltage) and left the R, X and B of
  the smaller line, so the raised line drew too little of the flow in the DC
  power flow. The raised line now counts as extra parallel circuits of its
  type: R and X are divided and B multiplied by the rating ratio (the
  convention of the simplification's equivalent lines). A line without a
  reactance first gets the one the builder derives from its length and
  voltage; one whose impedance cannot be derived is named in the result.
  The build result shows a new *Parameter Inference* section with the counts.

- **`solver.time_limit: 0` means no limit.** The schema documents 0 as
  unlimited, but the value was passed to the solver as is, and most solvers
  read a 0-second limit as "stop now" (HiGHS ends `TIME_LIMIT` before
  solving). A limit of 0 now leaves the solver's time limit unset for every
  solver and every model (dispatch windows, masters, MGA); Benders keeps its
  own caps (600 s per master solve until one has no plan, 300 s per
  subproblem day). The Studio's *Time Limit* box accepts 0 (shown as *No
  limit*) and limits above a day; it clamped a loaded 0 to 1 s and anything
  above 86 400 s to 86 400 s.

- **`n1_security_cost` covers each window's committed hours.** With a
  rolling-horizon overlap, the runner took each window's whole-window
  objective difference (with N-1 minus without) and scaled it by kept
  hours / window hours, so the overlap tail (solved again by the next
  window) leaked into the result. Both objectives are now valued over the
  window's committed steps, as the window's objective already is, and the
  year's value adds those. Runs without an overlap are unchanged; in a test
  with a load rising through the year the old value was 2 % too high.

- **The Plotly and Bokeh generation-mix charts show every per-unit
  investment.** They read only the old index-aligned
  `gen_investment_power` / `bat_investment_power` arrays; the per-unit
  datasets (`gen_investment_power/<unit>`, listed alphabetically rather
  than in configuration order) were ignored, so those investments and their
  cost were missing from the investments panel, and the Bokeh chart never
  added the batteries' cost. They now find each unit's configuration by
  name with the same helper as the matplotlib chart.

### Documentation

- **Equations render in every page and in the Studio's documentation
  viewer.** The glossary and 13 other pages wrote formulas between `$`
  signs, which the Studio's viewer does not read, and on the website two
  `$` of amounts such as "$/MWh" were sometimes taken as one formula, so
  the text between them was set as math. Formulas use `\( \)` and `\[ \]`
  only, and a `$` is always a currency sign.

- **`max_annual_system_cost` is described as what it is.** The field had no
  description, and its name reads as a cap on the total annual system
  cost. It is the annual investment budget: in every master mode it limits
  the overnight cost of what is built in each investment period (soft, 10 $
  per $ over it). The dispatch also uses it, scaled to the window, as a soft
  ceiling on the window's fuel, maintenance and fixed O&M cost. The schema
  description, the configuration reference and the Studio settings page now
  say so. The key is not renamed.

- **A node at sea takes the time zone of the nearest land.** A node whose
  coordinates fall in the sea (an offshore site, or a coastal node placed
  just off the shoreline) got the fixed zone of its 15° longitude band: an
  offshore node of an island ran on `Etc/GMT+5`, with no daylight saving
  time, instead of the island's own zone, so its local-time demand was
  shifted by an hour for half the year. The zone now comes from the nearest
  land within 200 km (rings searched every 2 km around the point; logged at
  info level). Only a node farther from land keeps the longitude-band zone
  and its warning.

- **Building the demand dataset no longer overwrites a model's country
  map.** Every dataset build (also the one TFT training makes) wrote
  `demand_xgb_country_map.json` into `$ESFEX_DATA_ROOT/data/models`,
  replacing the ISO3 → `country_id` encoding of the XGBoost model deployed
  there, even when the new model was saved elsewhere or not at all. The
  build now writes the map next to the dataset (and keeps it in the frame's
  `attrs["country_to_id"]`); `train_xgboost` saves it next to the model it
  writes, and the ECVI XGBoost backend reads the map next to the model it
  loads.

- **TFT training uses the dataset it was given, without the excluded
  country.** `train_demand_model(engine="tft", exclude_country=...)` built
  the dataset and dropped the country, then `train_tft_model` built the
  whole dataset again from disk: the excluded country leaked into
  leave-one-country-out training, and the build ran twice. The built
  dataset is now passed on (`train_tft_model(df=...)`); the XGBoost path
  also receives the full country map, so the excluded country keeps its id.

- **The cost breakdown's total is the sum of its components.** The penalty
  of the dispatch cost ceiling was in the objective and the breakdown's
  `total` but in no component (one year: total 2450.4 M$ against 2080.6 M$
  of components), and so was the battery year-end SOC shortfall (BAT-5). The
  ceiling is gone (above), the operating-budget penalty has its own entry,
  and the SOC shortfall is now in `soc_violation_cost`. The reporting
  entries `pe_electrolyzer_cost`, `v2g_compensation` and
  `operating_budget_excess` stay outside the total
  (`COST_BREAKDOWN_NON_COMPONENTS`). In a primary-energy run the old ceiling
  also counted the fuel-coupled units' `fuel_cost`, which they do not pay
  there; the operating budget counts the fuel bought instead.

- **The national demand model gets the features it was trained on.** The
  feature builder of ESFEX's national demand model (`demand_ml`, the XGBoost
  model the Studio's Demand Estimation falls back to without the density
  model, and the `xgboost` engine of the global demand projection) filled
  its 29 columns by position from an older 19-column layout: the country
  code held ln(GDP per capita), the GDP column held ln(total population)
  where the model expects ln(population density), urbanization held the
  World Bank percentage instead of the GHSL settlement class, the coordinates
  landed in the holiday columns, and the holiday distances, coordinates and
  daily temperature statistics stayed 0. The model's forecasts rested on
  inputs it had never seen. The features are now filled by name by the same
  code that builds the training dataset (`demand_training.hourly_feature_columns`):
  the country's code from the model's own country encoding (now shipped with
  the model as `demand_xgb_country_map.json`; a country the model was not
  trained on gets an unseen code, with a log message), its public holidays,
  the node's coordinates, the temperature with its daily maximum, minimum,
  range and 1-, 7- and 30-day means, degree hours on the model's 18/24 °C
  bases, and GDP per capita, population density and settlement class
  sampled at the node from the training rasters (the 2020 rasters for a
  later base year), moved over the forecast years by the GDP and population
  growth rates. A node whose GDP or population cannot be sampled, or whose
  temperature series has gaps, is an error (the Studio then falls back to the Archetype method); a missing
  temperature series is 20 °C and a missing settlement raster is class 10,
  as in the training data. The unused `hdd_base_temp` / `cdd_base_temp`
  fields of the Demand Estimation configuration are removed.

- **`esfex.workflows.estimate_demand` works again.** The scripting function
  imported helpers of a removed 3-hourly model and always failed with an
  `ImportError`. It now wraps the national demand model:
  `estimate_demand(iso3, latitude, longitude, year, temperatures_hourly=None,
  annual_demand_mwh=None, static_features=None)` returns the site's 8,760-h
  profile, in MW summing to `annual_demand_mwh` when given, else as shape
  factors with mean 1. The old arguments (GDP per capita, population,
  urbanization, `base_temp`, `beta_cdd`, `beta_hdd`) are gone.

- **Licensing of third-party data and libraries.** `REUSE.toml` declared
  every file in the repository, including the data derived from third-party
  datasets and the bundled JavaScript libraries, as Apache-2.0 by the ESFEX
  authors. Those files now carry their own copyright holders and licences
  (CC0-1.0, CC-BY-4.0, EPL-2.0, MIT, BSD-2-Clause, ISC, and `LicenseRef-`
  entries for Natural Earth's public domain, the UNdata terms of use, the
  Statistics Canada Open Licence and US-Government public domain), whose
  texts are in `LICENSES/`. The licence texts and `DATA_SOURCES.md` are
  now installed with the package (in its `.dist-info/licenses/` folder),
  included in the source distribution, and listed in the conda recipe next
  to `LICENSE`. ESFEX's own code and models stay Apache-2.0.

- **Package licence metadata names every shipped licence.** `pyproject.toml`
  declares an SPDX expression (`Apache-2.0 AND MIT AND BSD-2-Clause AND
  BSD-3-Clause AND ISC AND EPL-2.0 AND CC-BY-4.0 AND CC0-1.0 AND LicenseRef-…`)
  instead of `Apache-2.0` alone (PEP 639, setuptools ≥ 77), and so does the conda
  recipe. plotly.js now ships with `plotly.min.js.LICENSE.txt`, the licences of
  the dependencies it bundles (two of them BSD-3-Clause).

- **NPV retirement no longer keeps a round that makes the plan dearer.**
  A unit can have a negative NPV at `base_lcoe` and still be the cheapest
  way to serve its load. The NPV iteration kept any optimal re-solve, so
  retiring such a unit could raise the plan's total cost (a $32/MWh gas
  unit at a `base_lcoe` of $10/MWh, replaced by a $200/MWh peaker). A
  round is now undone, with a warning naming its units and both costs,
  when the re-solve's total cost is above the plan before's (relative
  tolerance 1e-6). The total cost is the master's objective, which already
  holds every existing unit's operating cost, fixed O&M, life extension and
  decommissioning over the modelled years. A myopic year's master models
  only that year, so the comparison also counts the retired units' later
  years as their NPV values them. Retiring a unit there can cost more in its
  own year (the decommissioning) and still be kept for the fixed O&M it
  saves later. The infeasible and curtailment-excess guards are unchanged.
  This applies to both `esfex run` (`MasterProblemAdapter`) and the Julia
  `solve_with_npv_iteration`. The Julia function also solves each master
  with `optimize_master!` now (the solver's numerical retry, and the warning
  for curtailment above the limit) instead of plain `optimize!`. New Julia
  helpers: `npv_round_reference_cost` and `cost_grew`.

- **A life-extended battery carries energy across TSAM periods.** With
  TSAM inter-period linking, the state of charge at each period boundary
  was bounded by the battery's rated energy only while the battery was
  within its `life_time`. A battery the master kept in service past its
  lifetime (life extension) could still charge and discharge inside each
  period, but its boundary SOC was held at 0, so it could not move energy
  from one period to the next (seasonal storage), and the master
  undervalued extending it. The boundary SOC is now bounded by the same
  energy in service as the period's own SOC: the rated energy within the
  lifetime, afterwards the life-extended MW at the battery's
  energy-to-power ratio. The master's day model, the TSAM chain and the
  capacity expressions now share one helper for an existing battery's
  power and energy in service. As before, the master does not degrade
  batteries.

- **The batteries the master builds degrade.** A battery technology's
  `degradation_rate` had no effect: what the master built kept the power
  and energy it was built with for its whole lifetime, in the master and in
  the dispatch, and a myopic year carried earlier builds at 0 %/yr. Each
  build now shrinks by `(1 − degradation_rate)^age`, age counted from its
  build year (0 in that year), exactly as an existing battery of that age:
  in the master's capacity state (`cap_bt_pow_*`, `cap_bt_en_*`), so the
  day's (or TSAM period's) charge, discharge and SOC bounds, the reserve
  headroom and the firm capacity of the adequacy constraint see it; in the
  reported `cumulative_bat_tech_power` / `cumulative_bat_tech_capacity`,
  which the dispatch receives as the built battery's power and energy (no
  further degradation); and in a later myopic year, which holds the build
  as an existing battery of its age at the technology's rate. Benders'
  copies and cut gradients degrade each build the same way. Fixed O&M stays
  on the power built, in the master and in the dispatch (the built
  battery's `fixed_cost` is scaled by rated / degraded power). With a
  non-zero rate the master now builds more storage, or builds it later, to
  hold the same power in later years, and the reported capacity of built
  storage falls year by year.
- **The master problem honours `MaxChargePower`.** The master bounded an
  existing battery's charge by its discharge power, so a battery that
  charges slower than it discharges (`MaxChargePower` < `MaxDischargePower`)
  recharged faster in the plan than in the dispatch. The charge is now
  bounded by the discharge power in service times the battery's own
  `MaxChargePower` / `MaxDischargePower` (degraded and life-extended alike,
  as the dispatch and the runner's life extension scale both ratings), in
  every master that builds the day from the dispatch's battery constraints
  (monolithic, TSAM, stochastic, MGA, myopic, Benders subproblems). Battery
  technologies have one power rating, so their charge power equals their
  discharge power, as before.

- **The master problem degrades existing batteries as the dispatch does.**
  An existing battery with a `degradation_rate` kept its rated power and
  energy in every master (monolithic, TSAM, stochastic, MGA, myopic,
  Benders), while the operational dispatch of the same year held it at
  `(1 − degradation_rate)^age` of its ratings, so the plan counted on
  storage the dispatch did not have (a 20 MW / 100 MWh battery aged 10 at
  5 %/yr: 20 MW in the plan, 12 MW in the dispatch). The master now ages
  it the same way (age = `initial_age` + years since the first planning
  year) in one place, `battery_power_in_service` /
  `battery_energy_in_service`, used by the day's (or TSAM period's) charge,
  discharge and SOC bounds, the TSAM boundary SOC, the reserve headroom,
  the firm capacity of the adequacy constraint and the reported capacity
  (`cumulative_bat_power`, `cumulative_bat_capacity`). Past its lifetime
  the master can keep at most the degraded power (it could keep the full
  rated power), the energy at the battery's own ratio, and a battery that
  retires pays its decommissioning on its degraded power, as generators
  do; the reported life-extension share is over the degraded power. The
  NPV of a battery degrades its revenue and operating cost over a myopic
  year's later years, and an NPV retirement decommissions its degraded
  power. Fixed O&M stays on the rated `MaxDischargePower`, as the dispatch
  charges it. Capacity built from a battery technology is still not
  degraded (as before), so a myopic year now carries earlier builds with
  no degradation, as perfect foresight counts them.

- **TSAM seasonal storage no longer creates energy.** With `use_tsam` and
  `tsam_inter_period_linking` (the default), the master chained its TSAM
  periods once each, in calendar order, between boundary levels of every
  existing battery and reservoir, while each period's cost, energy balance,
  RE target and curtailment counted as many times as the days it stands for
  (its weight, up to ~40 days in one case). A period that discharged on the
  chain had that discharge counted for all its days, and the period that
  recharged it counted its own, so over the year the master's batteries
  could discharge more than they charged and its reservoirs release more
  water than flowed in. In the 2049 master of that case (12 periods + 3
  critical days) the weighted change of stored energy was −1.28 TWh/yr and
  one existing battery delivered +170 GWh/yr net, which explains 2–5.5 of
  the 3.4–7 point gap between the master's renewable share and the
  dispatch's. On a test year of three day types the old chain put the
  renewable share at 47.1 % against the full year's 39.5 %; the new
  formulation gives the full year's plan exactly. The master now uses the
  superposition of Kotzur et al. (2018, *Applied Energy* 213:123–135): each
  period keeps its own storage trajectory from a free start level, and an
  inter-day level, one per day of the year and year-cyclic, moves by the
  change of the period that day belongs to and keeps every day within the
  storage's range (batteries: 0 to the energy in service; reservoirs:
  minimum to maximum level of the in-service capacity, with the evaporation
  decaying the level day by day). Each period then counts in the storage
  exactly as often as in the costs and balances: over the year a battery
  discharges its charge less its losses, and a reservoir releases its inflow
  less spill and evaporation. A reservoir with head-dependent power reads
  its head from a period start held at or below the reservoir's level on
  each of the period's days. Candidate battery technologies stay cyclic
  within each period, as before. `MasterProblemVariables.inter_period_soc` /
  `inter_period_reservoir` now hold the level at the start of each day of
  the year (keys `(unit, bus, day)`, day 0…364) instead of the K+1 period
  boundaries. The master grows by about 3 × 365 rows and 365 columns per
  battery bus and reservoir per year (plus 2 rows per hour of each period).

- **TSAM weights are the periods' day counts.** The clustering now returns
  the period of every day of the year (`TSAMResult.day_period`, which
  replaces `chronological_order`), passed to Julia per year as
  `tsam_day_period` (`MasterProblemInput.tsam_day_period` replaces
  `tsam_chronological_order`; the adapter's keyword likewise). Each period's
  weight is the number of days the map sends to it: a k-means cluster left
  empty takes its representative day instead of a weight of 1 that no day
  backed, and a critical day leaves its cluster (one day less) instead of
  the clusters being rescaled into fractions by the least-change correction,
  which still applies to representative days. The renewable profiles are
  then rescaled to each year's energy on these weights, as before. The
  master checks the map before building the seasonal storage (one entry
  per day of the year, every entry a period, each period's count equal to
  its weight) and stops with an error naming the year and period when it
  does not hold.

- **Curtailment above the annual limit stays the last resort whatever the
  penalties.** The master priced curtailment above `max_curtailment_ratio` at
  a fixed 10⁴ $/MWh, not scaled by a stochastic scenario's multipliers. With
  an RE shortfall price above it (`penalties.fre_penetration_loss`, or a
  scenario's `penalty_fre_penetration` multiplier) the master built
  renewables that curtailed far above the limit to meet its RE target. The
  excess is now priced at `curtailment_excess_penalty`: at least 10⁴ $/MWh
  and 100 × the dearer of the RE shortfall price and the curtailment cost of
  the scenario, so the limit keeps its priority. With the default penalties
  the price is unchanged.
- **The financial analysis values fuel at each year's price.** Fuel was
  valued at the flat `fuel_cost` in every year, while the dispatch grows it
  with its fuel's `price_growth_rate` (`fuels` block). The results file now
  records the growth rates and the base year
  (`system_configuration/fuel_price_growth`), and the financial analysis
  (per-technology report, investment metrics and the cost recalculation of
  files without a cost breakdown) grows each unit's `fuel_cost` by
  `(1 + rate)^(year − base_year)`, as the dispatch does. Older files keep
  the flat price, with a note in the log.
- **Fixed O&M of the batteries the master built is on their rated power in
  the financial analysis.** Since built batteries degrade, the power
  recorded for them in the results (`rated_power` of their
  `battery_discharge` dataset) was the degraded one, and the financial
  analysis charged their fixed O&M on it. The results now record their
  rated power, as for the configured batteries, so fixed O&M stays on the
  power built. Installed-capacity charts now show a built battery at its
  rated power, like the configured ones.
- **The financial analysis pays for every build.** The capex of the units
  the master built was booked on the year-on-year growth of their power in
  service: a build that only replaced retired or degraded capacity (a
  battery rebuilt as it degrades, a fleet kept constant) cost nothing. It
  is now each year's builds from the master's build records in the results
  file × the technology's investment cost, in the system cash flows, the
  investment metrics and the per-technology report (which booked no capex
  for built units). Files without build records keep the old estimate.
- **Preferences accept "no time limit".** The solver time limit in
  *File > Preferences… > Solver & Simulation* only took 60 to 86 400 s,
  although 0 means no limit (as in the project's Global Settings). It now
  takes 0 (shown as "No limit") and limits of more than a day.
- **A self-crossing zone outline has an area.** The Zone form measured a
  drawn development zone with the shoelace formula on the raw outline, so
  the lobes of a self-crossing ("bowtie") outline cancelled and a symmetric
  one showed 0 km². The outline is now repaired first (as the demand
  model's domain clip already did) and the areas of its parts are added.
- **`esfex.workflows.tsam_cluster` works.** It passed `n_periods` to
  `compute_tsam_periods`, which takes `num_periods` (TypeError), did not
  accept the 1-D demand series it documented, and described result fields
  (`representative_days`, `weights`, `mapping`) that do not exist. It now
  clusters an hourly series or an hours × nodes matrix and documents the
  real `TSAMResult` fields (`period_start_hours`, `period_weights`,
  `day_period`, `num_periods`, `critical_periods`).
- **XGBoost demand training into a new directory.** `train_xgboost` created
  the `cv_predictions` folder next to the model without its parents, so an
  output directory that did not exist yet stopped the training
  (FileNotFoundError) before the model was saved. It is created with its
  parents now.


- The Grid Builder page called the Natural Earth admin-1 boundaries used to
  name nodes offline "bundled". They are neither shipped nor downloaded on
  demand: the page now says where to put the shapefile
  (`$ESFEX_DATA_ROOT/data/gridded/shapefiles/ne_10m_admin_1/`) and that the
  step is skipped without it.

- **Coastal and border cells count in the density demand forecast.** The
  density engine (Grid Builder and Demand Forecast) used a 0.25° cell only
  when its centre was inside the study domain, so coastal cells centred at
  sea were dropped whole: An island country lost about a third of its cells
  and 7 % of its population, and coastal cities lost part of their share
  even when the total was scaled to a national figure. Every cell that
  overlaps the domain is now used, and its demand covers the share of its
  land inside the domain (density × land area × `w`, `w = min(1, area(cell ∩
  domain) / land area)`): a coastal cell whose land the domain covers counts
  whole, and a cell on a land border is split between the countries on
  either side. The model's predictors are unchanged (densities stay per km²
  of the cell's land). For that country the population covered rises from
  10.4 to 11.0 M (11.2 M with a detailed coastline) and the unscaled annual
  demand by about 4 %. The per-node area split of the study region weighs
  its samples the same way. `region_cells_025` now also returns each cell's
  fraction inside the domain, and `land_overlap_weight` gives the weight.

- **The line-loss repair can depend on the first solve's line directions
  (known limitation, 0.5).** When the lines discard energy in the first
  solve (surplus renewables, curtailment priced or capped), the repair holds
  each line of an over-losing step in the direction that solve gave it, and
  that direction is arbitrary there: A one-year master with 8 GW of PV costs
  6.69 G$ under Gurobi's barrier without crossover and 6.99 G$ under its
  default method (+4.4 %). A direction check that releases held line-steps
  whose reversal would lower the cost is implemented (5.77 G$ and 5.79 G$ on
  that master) but off: it took the repair from 3 rounds to 19 and the
  master 2.5 to 10 times longer, a TSAM year of one case from 0.5 h to over
  6 h. It comes back as an option once it is faster. The repair runs at most
  8 rounds, as before, and ends on its best round without over-loss.
- **Solves with HiGHS 1.16 (HiGHS.jl 1.27) no longer end
  `OTHER_ERROR`.** HiGHS 1.16 runs every solve of a process on one thread
  scheduler, sized by its first solve, and refuses a solve that asks for
  another thread count. The Julia `Manifest.toml` is not shipped, so a
  fresh install got that version, and a solve after one with another
  count failed: Benders' single-threaded subproblems after its master, or a
  second case with other `solver.threads` in the same Python process (121
  failed checks in the Julia tests). Every model ESFEX builds
  (`solver_model`) now resets the scheduler before a solve whose thread
  count changed (`sync_highs_threads!`); a run with one count is
  unaffected. Tested with HiGHS 1.14 and 1.16.


- **The Grid Builder says when it cannot name nodes offline.** Without the
  Natural Earth admin-1 shapefile (not shipped), the nodes Nominatim did not
  name kept "Node i" with no explanation, and every one of them tried to read
  the missing file again. ESFEX now logs a warning once, with the path to put the
  shapefile at, and the file is not looked for again.

- **Runs with GLPK work.** Every master solve set the solver output through
  `output_flag`, a parameter name only HiGHS has, so with
  `solver.name: glpk` the first master solve failed (`UnsupportedAttribute`)
  and the run aborted. The master now uses JuMP's solver-independent silent
  switch, as set from `solver.verbose`.

### Removed

- **The Bokeh and Plotly results-chart modules.** `results_charts_bokeh.py`
  and `results_charts_plotly.py` (about 3,200 lines) were not used: the
  results viewer and panel take their charts from `results_charts.py`, and
  Bokeh was not even a dependency. Their four tests went with them.

- The unused modules `availability_generator/solar_cf.py` and `wind_cf.py`
  (and their tests). Profiles are computed by `solarex` / `windrex` and, in
  the Grid Builder, by `open_meteo_weather`.

- The previous density model files (`demand_density_hourly_xgb.ubj`,
  `.feats.json`) and the scripts that retrained it on local civil time
  (`scripts/demand_model/clock_audit.py`, `clocks.py`,
  `series_clocks.csv`, `build_density_demand_dataset.py`,
  `train_density_demand_hourly.py`). The shipped model is fitted by the
  article's own pipeline; `scripts/demand_model/` now holds a copy of the
  article's model code, the provenance of every shipped file and
  `export_esfex_assets.py`, which writes them from the article's outputs.
- Clipping of the density model's inputs to their training range (a tree
  model is flat beyond its outermost split; the article does not clip).

- The unused `SimulationDialog` (`panels/simulation_dialog.py`) and the
  preferences `simulation.default_output_dir` and `advanced.cache_dir`,
  which were defined and translated but never shown nor read, with their
  translation strings.
- The unused per-node samplers of the demand-density model
  (`compute_node_areas_km2`, `sample_node_densities`,
  `sample_node_pop_density`, `sample_node_gdp_density`,
  `sample_node_pop_and_area`) and their private helpers: nothing outside the
  tests called them (the demand build works on the 0.25° cells).


- **The TFT demand engine, the gridded ECVI and the PyTorch dependencies.**
  XGBoost is now the only demand engine. The Temporal Fusion Transformer
  (`models/demand_tft.py`, `models/tft_inference.py`) had been disabled
  for some time (every TFT request already resolved to XGBoost), and the
  gridded ECVI (`models/ecvi_gridded.py`, with the script that prepared its
  CMIP6 sub-daily inputs, `models/download_cmip6_subdaily.py`) and the
  `GlobalDemandProjector` batch projector of `models/demand_projection.py`
  (with its CMIP6 / ERA5 point fetchers, annual trajectory and GDP
  elasticity) had no users. `torch`, `pytorch-lightning` and
  `pytorch-forecasting` are no longer dependencies, which takes about
  4 GB out of a Linux install (torch itself 1.6 GB plus some 2.5 GB of
  CUDA libraries it pulls in).
- The `--engine` / `-e` option of `esfex train-demand-model` (its only
  remaining value was `xgboost`), and the `engine` and extra keyword
  arguments of `demand_training.train_demand_model`. The command trains
  the XGBoost hourly shape model; `--engine` is now an unknown option.
  `DemandMLModel` accepts only `engine="xgboost"` or `"auto"` (the same
  model); any other engine raises `ValueError`.
- The unused demand-shape autoregressive lag columns (`shape_lag_1h`,
  `shape_lag_24h`, `shape_lag_168h`) of the training dataset frame, which
  only the TFT comparison read. The XGBoost features and model are
  unchanged.

- `demand_density_ml.gdp_density_point`, a point GDP-density lookup with its
  own interpolation between SSP steps that nothing in ESFEX called (the demand
  estimation reads each cell's SSP GDP and interpolates between steps itself).

## [0.3.0] — 2026-08-27

### Added

- **Country-scale OSM via Geofabrik** — a local `.osm.pbf` extract backend
  (pyosmium) that downloads the relevant regional extract once and filters it
  offline, replacing the rate-limited / frequently-degraded live Overpass API
  for large study areas. Region is auto-selected by domain span; overridable
  with `ESFEX_OSM_BACKEND`.
- **PyPSA-style equivalent-network reduction (L2+)** — collapses each bus
  cluster to one node substation with aggregated generation/load, meshed by the
  parallel equivalent of the original crossing lines (capacity summed,
  `1/x_eq = Σ 1/x_i`).
- **CMIP6 climate from the public Google Cloud (Pangeo) Zarr store** — driven by
  the SSP selected in Grid Builder step 3 (so the temperature-driven demand
  responds to the chosen pathway), cached offline; the Open-Meteo fallback gains
  spatial dedup to the model grid and a daily-limit fail-fast.
- **Offline admin-1 node naming** (Natural Earth) — names every node instantly
  with no Nominatim rate limit.
- **IEEE benchmark reproduction** (`esfex_benchmark_repro/`) — DC/AC-OPF
  validation harness and reference results against scipy / PyPSA / pandapower /
  PYPOWER / PowerModels / Sienna on the IEEE 9–300 and PEGASE cases.

### Changed

- Default minimum-voltage filter lowered from 110 to **66 kV** so regional
  subtransmission (which holds many grids together) is kept; node-count ceilings
  raised to 5000 for country-scale builds.
- OSM query decoupled (roads fetched separately, best-effort), wasteful fields
  trimmed, and per-tile results cached. Data-source labels are backend-neutral
  ("OpenStreetMap").

### Fixed

- **Per-generator big-M** in unit commitment so aggregated units are no longer
  clamped below their rated power (which stranded surplus and shed load at VoLL).
- Demand distribution now handles single-bus (node-mesh) nodes; density cells
  are clipped to the study domain; demand is oriented (nodes, hours) so the
  shed share isn't inflated.
- Multi-island study domains are kept intact; OSM-untagged voltages are inferred
  instead of defaulting to 220 kV; implausible generator capacities are capped
  per fuel; `bus_id` is namespaced per subsystem when merging.
- Benign Qt (signal disconnect) and JuMP (`model.ext` copy) warnings silenced.

## [0.2.6] — 2026-08-08

### Added

- **`esfex add-solver` / `remove-solver` / `list-solvers`** — install optional,
  commercial solvers (Gurobi, CPLEX, CBC, SCIP, Xpress) on demand into a
  dedicated Julia environment that is stacked on the load path, so it survives
  ESFEX upgrades and always targets the Julia the app actually uses. The install
  verifies the solver loads, so a licence/build problem is reported up front
  rather than mid-solve.

### Fixed

- **Solver availability** is now read from ESFEX's Julia environment (the shipped
  Project.toml plus the optional-solvers env), not from unrelated Python
  companion packages — the GUI no longer offers a solver the backend cannot
  load. A project that names a solver unavailable on this machine is coerced to a
  usable one on load instead of failing mid-solve with an empty result.
- **Method-specific solver options** (e.g. HiGHS `pdlp_scaling`) are no longer
  forwarded while the LP method is on *choose*; forwarding them aborted the whole
  model build on some solver builds.
- **Runner** now fails loudly when no operational window solves, instead of
  logging `completed: objective=$0` and exporting an empty result.
- **Grid Builder — transmission-only model.** The minimum-voltage floor is
  now enforced on the *built* network: the sub-floor distribution layer that
  leaked in (unknown-voltage features assigned a low voltage during the
  build) is collapsed, relocating its generation to the nearest transmission
  bus. Auto- transformers between voltage levels are sized by level
  (275→600, 220→400 MVA…) instead of a flat 100 MVA. Together these remove
  phantom transmission congestion — measured load shedding on a
  unit-commitment run of one island fell from ~37 % to ~5 %.
- **Grid Builder — step 3 data fetching.** World Bank macro indicators get a
  30 s budget with retries (was a single 15 s attempt), and Google Open Buildings
  (unavailable over source.coop's HTTPS glob) transparently falls back to
  Overture instead of failing the demand step.
- **Results charts** group generators by fuel when a system has no
  `TechnologyConfig` catalog (Grid Builder imports), instead of collapsing the
  whole fleet into a single *Other* bucket.
- **Map Results** system selector shows only the current run's systems; previous
  runs in the results directory (often other regions) no longer leak in.

### Changed

- **OSM fetching is faster.** Tiles are fetched concurrently across the Overpass
  mirrors, dense tiles subdivide on the first server-side timeout, and the query
  requests only what the builder consumes — `out center` (centroid) for
  point-like elements and `out geom` (full trace) for lines, dropping the blanket
  recursion that pulled every substation polygon vertex.

## [0.2.5] — 2026-08-06

### Added

- **Grid Builder — bounded reconnection & island cleanup** — a *Reconnect
  isolated ≤ N km* control connects each substation within N km of the backbone
  (tapping a nearby same-voltage line, or linking to the nearest same-voltage
  bus with a real-length line), then absorbs any component that remains
  dysfunctional — generation XOR demand — into the connected grid PyPSA-style:
  its generation/demand is moved to the nearest bus and the dead topology
  removed, while self-sufficient islands (generation **and** demand) are kept.
  Default 8 km; set to 0 to keep the network exactly as mapped.
- **Isolated load-island detection** — validation now reports a component that
  carries demand but has no generation and no path to any generator (unservable
  load the solver can only shed); this previously passed clean.

### Changed

- **Grid Builder data sources** — OSM, WRI, GEM and GridFinder are laid out in a
  single row and all enabled by default; combining them yields the most
  complete network.
- **Minimum generator capacity floor scales with the minimum voltage** — the
  wizard default tracks the voltage floor (~0.3 MW/kV; e.g. 110 kV → 35 MW) so
  distribution-scale plants don't clutter a transmission model as stranded
  islands. Edit by hand to pin a value; set to 0 to include every generator.
- Narrower element-tree and properties panels; compact *New System* dialog.

### Fixed

- **OSM fetch no longer silently returns partial data** — the Overpass fetch
  tiles the region at 1° (was 5°, which blew past the server timeout on dense
  regions and returned a fraction as a clean success), subdivides a tile that
  still times out down to 0.25°, re-queries a zero-element response once to rule
  out a dispatcher load-shed empty, retries transiently-failed tiles once, and
  warns loudly when coverage is incomplete.
- **Project save/load is faithful** — three data-loss bugs fixed: the
  generator→bus assignment (previously re-guessed by nearest coordinate and
  scrambled on every export/import), AC/DC & frequency converters collapsing to
  a self-loop, and a valid demand distribution being drained out of
  disconnected micro-grids. A Grid Builder network now round-trips with
  identical connectivity, stable across repeated export/import.
- **Generation deduplication** — OSM is authoritative and never merges its own
  units, so real multi-unit plants survive; a GEM/WRI plant is kept only where
  OSM is silent; a bare OSM location marker (no capacity tag) no longer drops
  the capacitated GEM entry; an OSM `power=plant` polygon is reconciled against
  its unit nodes (no double count; the polygon output excludes under-
  construction / decommissioning units); and only operating GEM plants are kept.
- **Transmission line ratings** — line circuit count is derived correctly from
  the OSM `cables` tag (3 cables = 1 three-phase circuit, not 3) and preserved
  as the maximum across merged segments, so a double-circuit backbone keeps its
  real thermal capacity.
- **Tooltips wrap to a logical width** instead of a single screen-wide line —
  implemented without a global event filter (which segfaulted alongside the
  embedded QtWebEngine map).
- Project export/import runs off the GUI thread; negative fuel `price_base` is
  accepted (waste-to-energy tipping fees); the QtWebEngine raster-tile memory
  budget is raised so large maps stop dropping tiles.

## [0.2.4] — 2026-08-03

### Added

- **Deterministic scheduled interruptions (maintenance / forced outages)** — a
  new interruptions calendar lets you take any electrical or primary-energy
  element out of service — fully or as a derate — over explicit time windows,
  and the optimizer respects them. Supported for generators, batteries, fuel
  sources, transmission lines, AC/DC and frequency converters, and transformers.
  Windows are edited in a D3 Gantt-timeline dialog (reachable from the toolbar
  and from **right-click → Schedule interruption** on an element in the tree),
  persist with the project, and compile into per-element, per-timestep capacity
  masks for the model — with no change to the operational formulation itself.

### Changed

- **Grid Builder — Bus Distribution unified** — the two-button flow (separate
  *Fetch demand* and *Distribute*) is replaced by a single method dropdown
  (spatial demand + building-footprint proxies) and one **Distribute demand**
  button; footprint options appear only for footprint methods. The step-3 demand
  and distribution labels were also tidied.
- **Validation dialog** — the *Auto-fix errors* button was removed (the
  underlying validation library function is unchanged).
- **System attributes** — the system name field now sits directly after its
  *Name:* label instead of being right-justified.
- **Interruptions calendar** follows the Studio's visual theme.

### Fixed

- **Large config and project save/load froze — or crashed — the GUI** — parsing,
  serialising and `.esfexp` bundling ran on the GUI thread, so a large
  multi-system file painted the progress dialog only partway and could crash Qt.
  Config load/save and project export/import now run on background workers while
  the window and its progress dialog stay responsive.
- **Grid Builder: demand distribution broke when CMIP6 was rate-limited** — a
  429 during the forecast fell back to a climate year that could carry NaN,
  which propagated into per-cell demand and then failed the whole bus
  distribution. Non-finite temperature and cell demand are now scrubbed, so
  demand and distribution compute from the fallback climate instead of breaking.
- **Grid Builder: CMIP6 climate fetch now retries** transient 429 / 5xx /
  network errors with exponential backoff instead of losing a node's future
  climate on the first throttle.
- **Grid Builder: availability profiles came back all-zeros** when the weather
  API rate-limited the concurrent requests; concurrency is capped and all-zero
  responses now trigger a retry.
- **Grid Builder: building footprints never downloaded** during bus
  distribution (Microsoft quadkey, Web-Mercator and GeoJSON parsing bugs).
- **Grid Builder: demand distribution reported "0 multi-bus nodes"** on all-HV
  grids where no bus was pre-tagged as load; it now falls back to all busbars.

## [0.2.3] — 2026-07-22

### Added

- **View a node's centroid on the map** — nodes are abstract and carry no
  permanent map marker (one would overlap the electrical and primary-energy
  elements), so a transient cue was added: the map flies to the centroid and
  drops a pulsing marker that removes itself after a few seconds. Reachable from
  a new **View** button next to the node form's centroid button (the former
  *Pick on map* is shortened to **Place**) and from **right-click → View on map**
  on a node in the element tree.

### Fixed

- **Generator type not preserved in non-English UIs** — the resource-type combo
  (Renewable / Non-renewable) showed translated labels while the model stores
  English literals, so editing generators in a non-English UI made every
  generator take the last-shown type and saved a localized string that broke the
  schema. The combo now keeps the English literal internally; legacy localized
  values in already-saved projects are normalized on load.
- **OTEC cycle diagrams under NumPy 2.x** — fluid saturation/entropy/enthalpy
  properties can come back as single-element arrays on some NumPy/CoolProp
  combinations, and `float()` on such an array is a hard error under NumPy 2.x,
  crashing the cycle-state and T-s / P-h diagram computations. These values are
  now coerced version-robustly.

### Changed

- **Grid Builder UI is now translated** — its labels, group boxes, checkboxes,
  radio buttons, buttons and tooltips were hard-coded English and never followed
  the selected language. All user-facing strings now use the translation system
  (en/es/fr/pt/ja), matching the Solar/Wind/Demand wizards.
- **New ESFEX logo** across the wordmark, window icon and documentation, with
  the splash logo no longer clipped and a smaller About-dialog logo.
- **Python support capped to `>=3.10,<3.14`** so installs on a too-new Python
  (which has no prebuilt wheels for the scientific stack and fails to build from
  source) get a clear resolver error instead of an obscure compiler failure;
  Python 3.13 is now an official supported/classified version.

## [0.2.2] — 2026-07-06

### Fixed

- **Studio usable on small laptop screens** — the properties panel no longer
  takes ~half the width and can only be hidden: its minimum width is now
  screen-scaled and the main splitter defaults to an 18/58/24 split, so the
  panel starts compact and can be dragged narrow. The default window size is
  clamped to the available screen. Fonts also fit: the base font now shrinks on
  small screens (it never did before), the ~46 hard-coded widget `font-size`
  stylesheets scale with it, and a "QFont: Point size <= 0" warning is guarded.

### Removed

- **Bundled Windows `.exe` installer** and its release build workflow. It
  masked rather than fixed the real Windows launch failure, which comes from
  installing Python via the **Microsoft Store** (a sandboxed, redirected
  filesystem that breaks native PySide6/Qt DLL loading). The README, the
  installation docs and the Studio's DLL-load error message now document the
  cause and fix (install Python from python.org or conda). The console-less
  `esfex-studio` launcher is unaffected.

## [0.2.1] — 2026-06-19

### Fixed

- **Windows: Studio launch crash from a Qt DLL conflict** — on systems with
  another Qt on PATH (a conda `qt-main`/`pyqt`/`qt6`, common in base Anaconda),
  `esfex studio` failed with `ImportError: DLL load failed while importing
  QtWidgets: the specified procedure could not be found`. PySide6's own bundled
  Qt is now put first on the DLL search path (and the conda dirs are skipped
  entirely when PySide6 is self-contained), so a foreign Qt can no longer shadow
  it. The error message for this case now explains the real cause (Qt conflict /
  wrong environment) instead of the misleading "reinstall PySide6".

## [0.2.0] — 2026-06-15

### Added

- **User-defined optimization constraints** — add custom linear constraints to
  the operational *and* investment models, either declaratively in the config
  (`custom_constraints`) or via plugin Julia overlays, editable from a GUI dialog.
- **French and Portuguese GUI translations** — `fr` and `pt` join English,
  Spanish and Japanese, in exact key parity (placeholders and Qt mnemonics
  preserved); the Preferences language list discovers them automatically.
- **GPU-accelerated demand inference** — XGBoost demand/density prediction runs
  on a CUDA GPU when one is available (auto-detected, large-batch only), with
  CPU fallback and an `ESFEX_XGB_DEVICE` override (~2.6× on realistic batches).

### Changed

- **Grid Builder is responsive on country-scale regions** — the "Building
  network" pipeline and the Step-1 fetch aggregation (polygon clip + dedup) now
  run on worker threads with live per-stage status and per-phase timings, so the
  Studio no longer freezes; the network build was also de-quadratized.
- **Availability profiles** — weather-based capacity factors are now the
  default for wind/solar. Queries are de-duplicated per ~11 km location and
  fetched concurrently with retry/backoff, so cost scales with distinct
  locations, not generator count (a country-scale build dropped from >30 min
  to ~1 min). A failed weather fetch leaves the unit without a profile
  rather than fabricating a flat value; thermal/hydro keep synthetic
  profiles.
- Project **status promoted from alpha to beta**.

### Fixed

- Grid Builder simplification: O(n²) dead-end bus pruning made linear.
- "Create new system" dialog widened so its window title is no longer clipped.

## [0.1.13] — 2026-06-14

### Added

- **Imported GeoAssets as workflow domains** — every area workflow (Grid
  Builder, Solar PV, Wind, Rooftop, EV, Demand) can define its study area from
  an imported GeoAsset (Shapefile/GeoJSON/KML/GPKG), dissolved into one boundary,
  instead of only a hand-drawn region. Fetched features are clipped to the exact
  polygon (no bbox contamination); GeoAssets persist self-contained in the
  project YAML/`.esfexp`.
- **Standardized domain definition** — one shared two-column control (draw a
  polygon **or** apply a GeoAsset) across all workflows, with equal-sized
  selector boxes and mutual exclusivity (last action wins).
- **Portable `.esfexp` project bundles** — export/import a complete project
  (config + demand + availability profiles) as a single self-contained file,
  with a progress dialog for load/save/export.

### Changed

- **Consolidated workflow wizards** — Solar PV, Wind, Rooftop and EV collapse
  from 8–9 single-column steps to 4 content-aware steps: related light panels
  sit side by side, wider panels (tables, charts) take full-width rows, and each
  step scrolls vertically only when needed so nothing is squashed or overflows.
- Toolbar: visible **Layer** / **Base Map** captions above their selectors, font
  scaling with the rest of the bar, and +20% headroom on the icon-scaling cap.

### Fixed

- **Wind workflow restored** — reconciled the GUI wind config with the current
  `windrex` API (fat GUI `WindConfig`; the analyzer adapter now builds the slim
  `windrex.WindConfig` it needs), and fixed turbine selection
  (`specific_power`). The Wind assessment runs end-to-end again.
- Grid Builder: `NameError` when applying a GeoAsset as the domain.

## [0.1.7] — 2026-06-10

### Added

- **Faithful OSM import as the only build mode** — the Grid Builder now always
  reconstructs the network from the source topology (substations, lines,
  transformers). The "skip incomplete" / "faithful import" toggles, the
  GridFinder source, and the dead snapping/interconnection parameters are gone;
  Step 2 is simpler and the build no longer emits spurious "isolated
  generation / no demand" warnings.
- **Spatially-explicit demand forecasting** — node demand comes from a trained
  hourly XGBoost density model evaluated per 0.25° grid cell: each cell's
  demand density (driven by SSP population and GDP rasters plus CMIP6
  multi-year climate) is multiplied by the cell area and summed per node, then
  anchored to a national total. This replaces the previous "national total ÷
  node count" proxy and produces realistic spatial and inter-annual variation.
- **Capacitated-transport distribution of demand to buses** — within a node,
  demand is split among load buses by solving a capacitated transportation
  problem (cells → buses, capacity = transformer MVA with a voltage-scaled
  fallback) instead of a Voronoi/nearest assignment. A bus serves a
  distribution territory bounded by its capacity, and demand spills to the next
  substation once the nearest one saturates.

### Changed

- **Grid Builder Step 2 layout** tidied (Target System / Node Placement), and
  the demand step exposes an SSP-scenario selector in place of a fixed GDP
  growth rate.

### Tested

- **End-to-end solvability** of the faithfully-built network (build → solve →
  validate), plus unit coverage for the per-cell density inference and the
  capacitated demand→bus allocation.

## [0.1.6] — 2026-06-08

### Performance

- **"Building network" no longer hangs on country-scale regions** — four
  independent O(n²) hot paths in the Grid Builder build pipeline are now
  linear: bus snapping (over-wide candidate window), disconnected-component
  bridging and equipment chaining (linear nearest-bus scans → projected
  KD-tree), line removal (per-fix list rebuild → batched), and per-edge
  bridge detection in electrical-parameter inference (a BFS per edge → a
  single iterative Tarjan pass). A ~25k-feature import of a whole country
  that previously hung for 20+ minutes now completes in seconds.

### Added

- **Demand visualizer** — a reusable Plotly demand chart (Grid Builder and node
  panel) with a date x-axis that auto-scales on zoom, a red mean line, and a
  deep "Demand statistics" panel.
- **Complete, functional built networks** — generators are assigned a fuel and a
  technology from a powerplantmatching-style taxonomy (CCGT/OCGT, steam and
  combustion engines, run-of-river/reservoir/pumped hydro, PV, on/offshore
  wind), lines get capacities and impedances from a standard line-type catalog
  (PyPSA-style r/x/c per km with an N-1 derate), and nodes are filled with
  default operating reserves and transmission losses. No more orphan generators
  without a fuel or technology.
- **Per-phase build timing** — the Grid Builder result panel now reports a
  "Timing" breakdown (seconds per build phase).

### Changed

- **Fuel Entry Point and Fuel Source unified** into a single "Fuel Source"
  concept across the model and the Studio GUI.

### Fixed

- **OSM fetch timeout on large regions** — the Grid Builder tiles large
  Overpass queries (a whole country) into sub-requests instead of failing on
  a single monolithic query, and normalizes wrapped longitudes so the
  WRI/GEM/GridFinder layers return data for areas crossing the ±180°
  meridian.
- **"Naming nodes" hang** — the node-naming step is time-boxed and the
  subsequent rendering no longer freezes the UI after large-region builds.
- **Map zoom-out and world wrapping** — the Grid Builder map is constrained to a
  single copy of the world: it no longer zooms out below 1× world size or pans
  onto wrapped copies of the globe (which produced out-of-range longitudes).
- **OTEC cycle diagrams across NumPy/SciPy versions** — thermodynamic state
  values are coerced to plain floats so the T-s / P-h loop arrays stay
  homogeneous (no ragged-array errors) and `mass_flow` is always a float,
  regardless of the installed NumPy/CoolProp build.
- **"Lines toward a centroid" after a rebuild** — the node-assignment spatial
  index cached on the centroid *count*, so a rebuild with re-clustered
  centroids of the same count reused a stale tree and collapsed the network
  toward the wrong centroids. It is now keyed on centroid content with a
  projected metric and exact-haversine refinement.

## [0.1.5] — 2026-06-06

### Fixed

- **Grid Builder demand forecast not persisted (#7)** — applying the step-3
  demand forecast only stored per-node summary stats and never wrote the hourly
  series to disk nor recorded a CSV path, so the saved config carried empty
  `demand_paths` and the runner had no per-node demand. The forecast is now
  written to per-node CSV files (under a `demand/` folder next to the project)
  and wired into each node, so `demand_paths` is emitted and the runner finds
  the files.

## [0.1.4] — 2026-06-06

### Added

- **Reservoir hydropower modelling overhaul (#4)** — hydroelectric generators
  are now dispatched against an explicit water-energy budget in both the
  operational dispatch and the capacity-expansion master, instead of being
  treated as firm capacity. Five behaviours, each independently optional and
  fully wired into the Studio GUI (en/es/ja):

    - **Energy budget** — water balance (inflow, turbining, pumping, spillage,
      evaporation) modelled in the master, correcting hydro previously
      over-credited as firm MW.
    - **Minimum environmental flow** — a mandatory ecological release floor.
    - **Seasonal storage** — reservoir level chained chronologically across
      representative periods (TSAM inter-period linking), so water banked in a wet
      season is available in a later dry one.
    - **Hydraulic cascade** — an upstream reservoir's release feeds a downstream
      reservoir, with an optional travel delay.
    - **Head dependence** — a depleted reservoir delivers less peak power, via a
      linear (LP-friendly) level-dependent power limit.

### Fixed

- **Deleting a system left orphan inter-system links (#5)** — links whose
  endpoints referenced a deleted system survived in the project and were
  silently dropped by the runner. Deletion now removes every link touching the
  system.
- **Grid Builder country detection (#6)** — step 3 reverse-geocoded the
  bounding-box centroid via Nominatim, folding territories into their
  sovereign state, finding only one country per region, and returning
  localized names. Detection is now offline and territory-aware: grid nodes
  are tested against bundled country polygons, surfacing every country the
  region intersects with correct ISO3 codes.

### Documentation

- New reservoir-hydropower formulation page documenting the water balance and
  all five behaviours as LP constraints; reservoir config/GUI fields and the
  constraint catalogue updated.
- README links the companion repositories and uses Harvey-ball icons in the
  feature comparison table.

## [0.1.3] — 2026-06-05

### Fixed

- **Grid Builder demand-forecast crash (#3)** — the forecast step's worker
  threads (country detection, World Bank / ERA5 fetch, ML forecast) updated Qt
  widgets directly, violating Qt's main-thread-only GUI rule and segfaulting
  (`Cannot create children for a parent that is in a different thread`). The
  heavy work still runs off the GUI thread, but every widget update is now
  marshalled to the main thread via a queued signal.

## [0.1.2] — 2026-06-05

### Added

- **Benders decomposition** as an optional master-problem solver
  (`master_problem.solver_method: monolithic | benders`): an investment-only
  master with `θ[y]` recourse variables plus per-representative-day dispatch
  subproblems and optimality cuts — beneficial for very large problems.
  Configurable (`benders_max_iterations`, `benders_tolerance`,
  `benders_lol_penalty_cap`) and selectable from the Studio. Monolithic remains
  the default.
- **OpenSSF Best Practices** badge.

### Fixed

- **Grid Builder bus-distribution step no longer freezes the UI** on
  whole-country footprint sets: classification and nearest-bus assignment run in
  a background thread, with a vectorised classifier, a single centroid pass, and
  `np.bincount` accumulation.

## [0.1.1] — 2026-06-04

### Fixed

- **Grid Builder demand forecast crash** — the per-node forecast read
  `latitude`/`longitude` on grid nodes, but `GuiNode` exposes its position as
  `centroid_lat`/`centroid_lng`.
- **Fuel-entry-point duplication crash** — duplicating a fuel entry point used
  `coordinate.latitude`/`.longitude`, but `GeoPoint` uses `lat`/`lng`.
- **GeoJSON fuel-entry import** — fuel entry points were built with invalid
  `max_import_rate`/`import_cost` keyword arguments; import parameters now pass
  through the `fuel_params` mapping.
- **GeoJSON node import** — nodes are created from `Point` features and snapped
  to the nearest existing node by great-circle (haversine) distance, instead of
  always attaching to the first node.

### Changed

- Native Julia test suite expanded from smoke tests to full unit and
  end-to-end model-solve coverage, reported to Codecov under a `julia` flag.

## [0.1.0] — 2026-06-02

First PyPI release of **ESFEX — Energy System Flexibility**.

Hybrid Python/Julia framework for power-system capacity expansion and
operational dispatch under high renewable penetration: two-stage decomposition,
DC/AC optimal power flow, N-1 security, frequency stability, battery storage,
sector coupling (electrolyzer, primary energy, EV/V2G, rooftop solar),
MGA/SPORES, stochastic programming, Sobol sensitivity, and a GIS-based Studio.
Includes a directory-based plugin system with a GUI **Plugins** menu
(`PluginsDialog`: list, install from ZIP or Git, enable/disable, uninstall).
Includes the unit-commitment load-shed fix, the test/coverage expansion, and
full packaging (CI, Apache-2.0, REUSE-compliant).

[0.1.6]: https://github.com/Net-Zero-Horizon/ESFEX/compare/v0.1.5...v0.1.6
[0.1.5]: https://github.com/Net-Zero-Horizon/ESFEX/compare/v0.1.4...v0.1.5
[0.1.4]: https://github.com/Net-Zero-Horizon/ESFEX/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/Net-Zero-Horizon/ESFEX/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/Net-Zero-Horizon/ESFEX/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/Net-Zero-Horizon/ESFEX/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Net-Zero-Horizon/ESFEX/releases/tag/v0.1.0
