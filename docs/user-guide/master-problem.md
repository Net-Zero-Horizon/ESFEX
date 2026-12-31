# Master Problem (Capacity Expansion)

The Master Problem is the first stage of ESFEX's two-stage optimization [**[24]**](../reference/bibliography.md#ref24), [**[25]**](../reference/bibliography.md#ref25). It runs only in `simulation_mode: development`. It decides **what to build, when to build it, and how long to keep ageing units online** over the planning horizon, minimizing the discounted cost of the system [**[26]**](../reference/bibliography.md#ref26). The second stage, operational dispatch, then runs every year at full time resolution with the capacity the master chose.

The Master Problem answers questions such as:

- How much solar PV, wind or battery capacity should be built, at which node, and in which year?
- When do existing generators reach the end of their lifetime, and is it cheaper to extend them or replace them?
- Is transmission expansion between nodes cost-effective?
- What does a cost-optimal path to a renewable-share target look like?

```
                          MASTER PROBLEM
                    ┌──────────────────────────┐
                    │ perfect_foresight:       │
                    │   all years in one model │
                    │ myopic:                  │
                    │   one model per year     │
   INPUTS ─────────►│                          ├──────► OUTPUTS
   • technologies   │ Minimize discounted:     │        • MW / MWh built per
   • demand file    │   investment cost        │          technology, node, year
   • RE target path │   + life-extension,      │        • life extension of
   • fuel and O&M   │     decommissioning and  │          ageing units
     costs          │     fixed O&M cost       │        • transmission expansion
   • availability   │   + representative-day   │        • RE share per year
     profiles       │     operating cost       │
                    │   + slack penalties      │
                    └──────────────────────────┘
                              │
                              │ capacity per year
                              ▼
                    ┌──────────────────────────┐
                    │  OPERATIONAL DISPATCH    │
                    │  (year by year,          │
                    │   rolling horizon)       │
                    └──────────────────────────┘
```


---


## How It Works


### Linear Program

The Master Problem is a **linear program (LP)**. All investment variables are continuous, so a result reads "build 87.3 MW of solar PV at node 2 in year 5", not "build or don't build a 100 MW plant". Age-based retirement is computed when the model is built; keeping a unit past its lifetime is a continuous life-extension decision (see [Retirement and Life Extension](#retirement-and-life-extension)). The representative days inside the master are dispatched as economic dispatch, without unit commitment binaries.


### Planning Mode

`master_problem.planning_mode` selects how the years are coupled:

| Mode | What is solved | Consequence |
|------|----------------|-------------|
| `perfect_foresight` (default) | One model covering every year of the horizon | Investment timing sees all future demand, costs and targets |
| `myopic` | One single-year model per year, solved in sequence; capacity built in earlier years is added to the system as existing capacity. Each year's model reads that year's block of multi-year availability and inflow profiles | Each decision only sees the current year |

In `myopic` mode, each year's model starts from the base-year fleet aged by the number of years elapsed. The capacity built in earlier years is added as existing units: one unit per technology and build year, on the buses where it was built, with the technology's operating parameters. A unit sits on one bus of each node, so where a node has capacity on several buses there is a second unit for its second bus, and so on. Each unit ages from its build year with the technology's degradation rate (a battery technology's too) and retires at the end of the technology's `lifetime`, as perfect foresight counts its investments. The `invest_max_power` / `invest_max_capacity` of each technology limits the capacity built and in service, as in perfect foresight, so every year's model can only build what the earlier years' builds still in service leave; a build that retires frees its room. Transmission built in earlier years is existing capacity on its corridor's lines, and the year's model may add only what is left of the corridor's `transference_invest_max` (earlier versions gave the builds to the network only for the dispatch, so every later year's model started from the original lines and could build, and pay for, the same corridor again). The operational dispatch of each year receives the capacity of that year's model: the existing units plus, per technology, what was built that year and what is left of earlier builds. Every build is carried as the master made it, however small, and a battery's power and energy always together, so the dispatch and the later years see the capacity the master paid for. Only solver noise is dropped: every master reports a capacity of at most 10⁻³ MW or MWh (1 kW) as 0, and room of at most that much left under an investment limit counts as none. An interior-point solve without crossover leaves such values (10⁻⁶ MW at a bus, a limit left at 3·10⁻⁷ MW); carried as existing units they gave the next year's model rows like `gen ≤ 2·10⁻⁹` that made it numerically fragile.

A build with a construction time (`lead_time`) is chosen by the model of the year it enters service, as if it had been ordered that many years before: none can enter before the run's first year + `lead_time`. It is paid for in the years of its construction, which are already planned, with what they left of `max_annual_investment`; the earlier years have the first claim on that money. The choice assumes that the demand and costs of the year of entry were known when the work started; each model still sees one year only. The formulation is in [Construction Time](../formulation/capacity-expansion.md#51a-construction-time).

Each year's objective holds that year's operating cost and one year of annuities on what that year builds. Capacity built earlier is existing capacity in that year's model and its annuities are not part of the objective, so a year that builds little has a much lower objective than the years before it. The log therefore reports each year's cost as its objective plus the annuities that year pays on the capacity earlier years built and that is still within its lifetime (`Myopic year <year>: master objective $… + $… annuities of capacity built in earlier years = $…`), and at the end the sum over the years. These yearly costs are comparable with the years of a perfect-foresight plan, where every year pays the annuities of all the capacity in service. This is reporting only: each year's model is solved as before.

A model stopped by the solver's `time_limit` (or another limit) with a feasible plan is used, with a WARNING giving the gap (see [Solver Guide](solver-guide.md#time-limits)). A Gurobi solve that ends `NUMERICAL_ERROR` or stalls short of optimal (`SUBOPTIMAL`, reported as `LOCALLY_SOLVED`) is first solved once more with the homogeneous barrier ([Solver Guide](solver-guide.md#numerical-trouble-in-a-master-problem)). If a year's model is not optimal otherwise, the myopic run stops with an error that names the year, the solver status and, for an infeasible model with a solver that can compute one (HiGHS and Gurobi can), the constraints that cannot hold together. Later years would otherwise plan from a fleet without that year's builds, and no dispatch is run on the partial plan; `esfex run` then reports the failure and exits with code 1.

A myopic run keeps a checkpoint after every year it plans and every year it dispatches: an interrupted run (killed, a crash, a lost licence, a time limit; also a year whose model was not optimal, once the case is fixed with `--force-resume`) continues from the first year it did not complete with `esfex run -c CASE --resume` (see [Resuming an Interrupted Run](cli.md#resuming-an-interrupted-run)). Perfect foresight solves the horizon in one model and cannot be resumed.

The two modes treat the RE target differently. See [RE Penetration Trajectory](#re-penetration-trajectory).

MGA/SPORES runs only in `perfect_foresight` mode.


### Solver Method

`master_problem.solver_method` selects how the model is solved:

| Method | Description |
|--------|-------------|
| `monolithic` (default) | One LP that holds the investment variables and all representative-day dispatch |
| `benders` | Benders decomposition: an investment master with one recourse variable per modelled day of each year, and one operation subproblem per day (representative and critical), solved at the same time in `benders_processes` processes. The master shares the year's curtailment limit, CO2 budget, RE target and growth cap out among its days. Master and subproblems use the configured solver, with the master's options (`solver_options` over `solver.options`). Iterates until the relative gap is below `benders_tolerance` or `benders_max_iterations` is reached |

Benders solves the same problem as the monolithic master and reaches the same optimum: the same investment constraints and costs, the same operation of the representative and critical days with the full loss-of-load penalty, each year's fuel prices and the fuel block, the same annual curtailment limit (`max_curtailment_ratio`, with curtailment above it priced as in the other masters), and the same annual RE target, growth cap and CO2 budget. If it stops at `benders_max_iterations`, it returns the plan of its best iteration together with that plan's operating cost: a feasible plan that is not proven optimal, as a monolithic master stopped at a time limit. The run goes on with it and logs a warning with the plan's cost, the lower bound and the gap between them. Each iteration logs its bounds and the operating cost by term (generators, load shed, RE target shortfall, …); `logging.console_level: debug` adds each year's cost, the capacity the master builds each year and the seconds the master and the days took.

**Processes.** The day subproblems do not depend on one another, so several processes solve them at the same time. `benders_processes` says how many:

| `benders_processes` | Processes |
|---------------------|-----------|
| `0` (default) | Automatic: as many as the machine has CPU threads, at most one per day subproblem (modelled days per year × years) |
| `1` | None besides the run's own, which solves the days one after another |
| `n` > 1 | `n` worker processes on this machine, at most one per day subproblem |

ESFEX starts the worker processes, deals the days out among them and ends them with the run; the plan does not depend on their number. Each process loads ESFEX and holds its share of the days in memory, so more processes take more memory, and starting them takes over a minute before the first iteration: on a shared or small machine give a number, and solve a small case with `benders_processes: 1`. HiGHS solves each subproblem with one thread; another solver uses `solver.threads` threads in each process.

!!! note "Benders: limitations"
    - Benders always uses the days of the monolithic master (the default representative days and the [critical days](#critical-days)). With `use_tsam: true`, with investment-target custom constraints, with `budget_scope: total` or with alternative plans (`mga.enabled`, MGA and SPORES), the run solves the monolithic master instead, with the monolithic master's solver method, and logs a warning saying why.
    - Benders ignores `stochastic: true` (with a warning) and solves the master deterministically.
    - With construction times (`lead_time`, or a unit whose `in_service_year` is after the first year), `transmission_interfaces` or penalties that differ between systems, the run stops with an error that says so.


### Representative Days

The master cannot dispatch every hour of every year. Instead, it builds a full dispatch model (generation, storage, curtailment, load shedding, reserves) for a few **representative days** per year, and checks the planned capacity against them.

By default the days are chosen once for the whole horizon, on the horizon-mean demand and the horizon-mean renewable availability (the mean over the planning years of each hour of the year), so that the days hold the year's demand energy and renewable energy:

1. The day with the highest hourly total demand (summed over all nodes) is always selected, so the master sees the peak.
2. The year is split into `representative_days` equal segments, and every segment other than the peak day's gets one day, at least `min_day_separation` **days** away from every other selected day.
3. Within their segments, the days are chosen so that, for the system demand and for every renewable availability profile the master uses (the existing renewable generators' and the renewable candidate technologies', one per distinct profile, averaged over the nodes where the units sit or may be built), the mean over the selected days is as close as possible to the annual mean: ESFEX minimises \(\sum_f (\bar{x}^{days}_f / \bar{x}^{year}_f - 1)^2\), first picking one segment at a time, then moving one or two days at a time while that lowers the error.

Since every day stands for the same number of days of the year, this keeps the demand energy, and the energy per MW of solar or wind, that the master sees on its days equal to the year's. Earlier versions took the highest-peak day of each segment from the demand alone. Where hot days are also sunny and windy, those days overrated demand and renewables. In one case with 5 days the master saw 6 % more demand, 14 % more sun and 45 % more wind than the year had. It then reported much more renewable energy than the hourly dispatch of the same plan delivered, and retired thermal plants the real year still needed. With the new choice all three are within 1 %.

The log lists, for the demand and each renewable profile, the mean on the days over the annual mean ("Representative days mean / annual mean: demand 1.002, …"), and warns when one is off by more than 10 %. With few days a strongly seasonal profile cannot be matched: a profile that is zero for two thirds of the year is either on 1 of 5 days (0.6 ×) or on 2 (1.2 ×). Use more days (`representative_days`), or TSAM (`use_tsam`), when the warning names a profile that matters.

Every profile has the same say in that error, whatever capacity stands behind it. That is the default of the established tools: tsam, PyPSA-Eur, GenX and TimeSeriesClustering.jl give each series the same weight once it is scaled to its own range, with weights only by hand; ReEDS weighs the sites of one technology by their capacity within that technology's profile. With few days a small profile can therefore move the days and the plan: on a 136-bus system with 5 days, a change in the availability of a 17 MW small-hydro unit moved 4 of the 5 days and the master's new wind of the first year grew by 58 %, while the hourly dispatch of the two plans cost the same within 0.4 % over the year. Few days fix the annual means only and leave the optimum flat; compare the plan with more days (`representative_days`) before reading much into one technology's build.

Every planning year then models the **same calendar days**, each with its own demand and its own block of multi-year availability profiles; in `myopic` mode every annual master uses them too. The weather sample is therefore the same from year to year, and the RE share of a fleet that does not change does not swing between years. The log lists the dates ("Representative days, the same for every planning year: …"). Earlier versions chose each year's own peak days.

Each representative day's cost is scaled by (days in the year) / `representative_days`, so the days stand in for the full year (with critical days, see below, the representative days share the days the critical days leave). More days give better accuracy but a larger model:

| Representative days | Use case |
|---------------------|----------|
| 3 | Screening and parameter tuning |
| 5 (default) | Standard planning studies |
| 7 to 10 | Final studies |

### Critical Days

Days chosen to match the year's average energy miss the days on which renewables cover the least of the demand: a cloudy, windless day in the dark season. A master that never sees such a day plans too little firm capacity and storage energy, and the hourly dispatch then sheds load on those days (in one myopic run, 0.2 to 1.1 % of the yearly demand, at night and in the early morning, mostly from October to December, while every master planned no shortage). Each master therefore also models `critical_days` **critical days** (default 3; 0 disables them), besides the representative days or the TSAM periods:

- They are the days with the largest **net load**: on the horizon-mean system demand and renewable profiles (the same data as the representative days, so the same days for every planning year and every annual master in `myopic` mode), the day mean of demand / annual mean demand − renewable supply / annual mean renewable supply. The renewable supply sums the renewable availability profiles (those of the representative days), each weighted by the capacity behind it: the rated power of the existing renewable units plus the `invest_max_power` of the renewable candidate technologies that use it. A profile then weighs by the energy it can give the system the master builds (in one case, utility PV about 78 % and wind 22 %). The renewable supply is scaled to the annual demand, so a day ranks by how much of its demand renewables leave uncovered.
- Days already modelled are skipped, and the critical days are at least `min_day_separation` days apart, so one dark spell gives one day.
- Each critical day stands for **the days of the year most like it**, itself included. Every day of the year is compared with all the modelled days (representative and critical) on the steps of the two series above, demand over its annual mean and renewable supply over its annual mean; the days that are nearer to a critical day than to any other modelled day are the days it stands for. A critical day unlike every other day of the year stands for one day. With TSAM those days leave their clusters and join the critical day's period, so every weight stays a count of days for the seasonal storage. The representative days share the remaining days: their equal weights are scaled down and corrected by a small least-change step so that the year the master sees keeps the demand energy and the energy per MW of every renewable profile of the representative days alone. The critical days therefore add the shortage case, with the weight it has in the year, without making the year darker.
- Storage, reserves, curtailment and every other constraint work on a critical day as on any other modelled day; with TSAM inter-period linking each critical day is a day of the year in the storage's inter-day state.

The log lists their dates and, in brackets, the days of the year each stands for ("Critical days (lowest renewable supply against demand), the same for every planning year, with the days of the year each stands for (itself and the days most like it): …") and the weighted mean of every profile over its annual mean on all modelled days. In one case (25 years, PV and wind, 1-h resolution) the three most critical days are 20 Mar, 31 May and 20 Oct: daily net loads 0.70, 0.67 and 0.62 against a 99th percentile of 0.53, with PV at 31 to 48 % and wind at 2 to 9 % of their means. The October day sits in the spell on which the dispatch shed most (days 289 to 292).

Benders (`solver_method: benders`) models the critical days too, with the same weights, each in a subproblem of its own.

### TSAM Clustering

With `use_tsam: true`, the default selection is replaced by time-series clustering. In that case `representative_days` is ignored (`min_day_separation` still spaces the critical days, which are added to the periods). The daily profiles of demand and of the availability of the renewable generators and renewable candidate technologies (one per distinct profile), averaged over the planning years (each year's block of a multi-year profile, a shorter profile repeating, as in the dispatch), are clustered once into `tsam_num_periods` representative days (`tsam_method: kmedoids` or `kmeans`), and every year (every annual master in `myopic` mode) uses the same days and weights with its own demand and profiles. Each day is weighted by the size of its cluster; the peak-demand day replaces the representative of its cluster.

Weighted by the cluster sizes, the periods rarely hold exactly the year's sun and wind (in one case with 12 periods: 8 % more PV and 13 % less wind than the year). Once the periods are fixed (with the critical days and their weights), every master rescales each renewable availability profile on the periods so that their weighted energy equals the year's, for every planning year: each period keeps its shape, values are capped at full availability, and the energy a capped hour cannot take goes to the other hours of the periods (the rescaling of the `tsam` library). The critical days are kept as they are (raising their sun and wind would remove the shortage they stand for); the other periods carry the correction, so the year still matches. Only the master's copy of the periods changes; the dispatch reads the original profiles. The demand is not rescaled: it is the main clustering feature and its periods stay close to the year (in that case: within 1 %). The log lists the weighted mean of each profile on the periods over its annual mean before the rescaling ("TSAM periods (before rescaling the renewable profiles) mean / annual mean: …") and after it ("TSAM periods with the renewable profiles rescaled to the year's energy, mean / annual mean: …"), 1.000 unless the cap stopped a profile, which a separate line names. If a series is still off by more than 10 % (the demand, or a profile held back by the cap), a warning advises more TSAM periods (`tsam_num_periods`). With `tsam_inter_period_linking: true`, existing batteries and reservoirs carry energy across the year (seasonal storage), as in Kotzur et al. (2018): each period keeps its own charge and discharge pattern from a free start level, and an inter-day level, one per day of the year, moves by the change of the period that day belongs to and stays within the storage's range on every day. Each period thus counts in the storage as many times as in the costs and energy balance (its weight): over the year a battery discharges no more than its charge less its losses, and a reservoir releases no more than its inflow. A battery kept past its `life_time` by life extension carries its life-extended energy. Candidate battery technologies stay cyclic within each period. Earlier versions linked each period once, in calendar order, while its energy counted for all the days it stands for, which let the master draw energy from nowhere and overstate the renewable share it could reach. The model grows by about 3 × 365 rows and 365 columns per battery bus and reservoir per year.

With `tsam_inter_period_linking: true` (the default), the levels of the batteries, existing and candidate, and of the reservoirs run through every day of the year, so storage filled on some days can be used weeks later. For each battery or battery technology, at each node (or zone) and in each year, that adds 365 variables and 1,095 rows, plus the variables and rows of each period. On synthetic systems of 4 to 8 nodes with three battery technologies (1–8 h, 8–48 h and 24–500 h), linking the three made the master take 4 to 5 times longer to solve with HiGHS than linking none; linking only the 24–500 h one, about twice as long.

`inter_period_linking: false` on a battery or battery technology closes each of its periods on itself (it ends at the level it starts with, which the model chooses), as with `tsam_inter_period_linking: false`, while the others stay linked:

```yaml
    battery_technologies:
      li_ion:
        name: Li-ion
        inter_period_linking: false    # 1-8 h: shifts energy within the day
        # ...
```

Turn it off, when the master is too slow, for batteries of a few hours, which hold too little energy to carry it between days. In those synthetic systems the plan was the same with only the 24–500 h technology linked as with the three (energy built within 0.1 %, cost within 0.02 %). Keep it on for storage meant to hold energy for days or weeks: without it, the master did not build the 24–500 h technology at all.


### Time Resolution

The master works at `temporal.resolution_hours`. Demand is aggregated with the **maximum** of each block, so peaks are kept. `temporal.investment_resolution` is the length of an investment period in hours (default 8760). It is converted to whole years (`investment_resolution ÷ 8760`, minimum 1). Investment variables exist only in the first year of each period; for example, `43800` gives one investment decision every 5 years.


### Objective and Discounting

The objective is the discounted sum of the yearly costs, with year 1 undiscounted:

\[
\min \; \sum_{y=1}^{Y} \frac{1}{(1+r)^{y-1}} \left[ C^{inv}_y + C^{ext}_y + C^{dec}_y + C^{op}_y + C^{slack}_y \right]
\]

- \(C^{inv}_y\): **investment annuities**. Every MW (or MWh) built pays \(\mathrm{CRF}(r, L) = r(1+r)^L / ((1+r)^L - 1)\) times its overnight cost in each year it is in service inside the horizon, from the first year of its investment period until it reaches its lifetime \(L\) (\(1/L\) per year when `discount_rate` is 0). This covers technologies (`invest_cost` × MW, `lifetime`), battery technologies (`invest_cost_power` × MW + `invest_cost_energy` × MWh, `lifetime`), transmission (`transference_invest_cost` × MW, 40 years), converters (`invest_cost`, `life_time`), reservoir capacity (`reservoir_invest_cost`, the generator's `life_time`), and primary-energy storage, transport and electrolyzers (their `lifetime` / `life_time`). Nothing is charged after the horizon, so a plant built in the last years pays only for the years it serves, not its whole overnight cost (as in GenX and PyPSA). A technology or battery technology with a construction time (`lead_time`) also pays the interest of the years it is being built.
- \(C^{ext}_y\): life-extension cost of existing units kept beyond their lifetime.
- \(C^{dec}_y\): decommissioning cost of existing units when they retire.
- \(C^{op}_y\): representative-day operating cost scaled to the year. It includes fuel, fixed and maintenance cost of existing units and new technologies, plus the penalty terms of the dispatch (unserved energy, curtailment, reserve and inertia shortfall), the RE-target shortfall at `FRE_penetration_loss` per MWh, the renewable energy above the RE growth cap that cannot be curtailed at `loss_of_load` per MWh and the CO2-budget violation.
- \(C^{slack}_y\): the investment spent in the year over `max_annual_investment` (with `budget_scope: total`, the investment plus the year's operating cost), at `investment_budget_violation` (10 \$ by default) per \$ exceeded, and the capacity-adequacy shortfall, at `loss_of_load` (VOLL) per MWh for each hour of the node's peak period. Neither makes the model infeasible. The budget binds unless a build over it saves more than that many times its overnight cost: a MW that avoids load shed at VOLL for many hours a year can, so a plan short of firm capacity may still go over the budget (the diagnostics report `budget_y*`). Raise `penalties.investment_budget_violation` to hold it.

`r` is the system's `discount_rate` (default 0.05). A higher rate favours deferring capital-intensive investment.

Earlier versions charged the full overnight cost in the build year, with no salvage value at the end of the horizon, so capacity built late in the horizon was rarely worth building. They also priced the budget and adequacy slacks at a fixed internal penalty of 1 M\$ per unit, so going over the budget cost 1 \$ per \$ and the budget had no effect, and they held the RE target on every representative day instead of over the year.


---


## Investment Decisions

The master only invests through **candidate technologies**. Existing `generators` and `batteries` are not investment candidates. Their `invest_cost` is used only to price life extension; a battery's `invest_max_power` only places it at a node in the representative days.

| Investment | Defined by | Units | Bounded by |
|------------|------------|-------|------------|
| Generation capacity | `technologies` | MW | `invest_max_power` |
| Storage power / energy | `battery_technologies` | MW / MWh | `invest_max_power` / `invest_max_capacity`, and E/P ratio between `min_duration_hours` and `max_duration_hours` |
| Transmission | `nodes.transference_invest_cost` / `transference_invest_max` | MW | `transference_invest_max` (same expansion in both directions; all the lines between the same two nodes share it; on two buses joined by a transformer and no line, it raises the transformer's rating) |
| Fuel storage / transport | `fuel_infrastructure` storage facilities / pipelines (`investment_cost` per fuel), with primary energy on | units, units/day | each one's `invest_max_capacity`, or `expansion_limit` × its capacity; without a cost or a limit it is not expanded |
| Electrolyzers | `electrolyzers` (`invest_cost`), with primary energy on | MW | `invest_max_power` |
| Reservoir capacity | generator `reservoir_invest_cost` / `reservoir_invest_max` | MWh | `reservoir_invest_max` |

`invest_max_power` and `invest_max_capacity` are per-node lists. Each value is a **cumulative** cap on what can be built at that node over the whole horizon. The master decides each build once per node; a node with several buses shares it among its load buses by their shares of the node's demand. Nodes can also be decided together, in [investment zones](#investment-zones). A value of `0.0` disables investment at that node. The overnight cost of the technologies, battery technologies, transmission and reservoirs built in each investment period is limited to the system's `MAX_ANNUAL_SYSTEM_COST`; going over it costs 10 \$ per \$ exceeded.

```yaml
systems:
  island:
    technologies:
      solar_pv:
        name: Solar PV
        type: Renewable
        fuel: Sun
        invest_cost: [800000.0, 800000.0]       # $/MW, per node
        invest_max_power: [500.0, 200.0]        # cumulative MW per node
        eff_at_rated: [1.0, 1.0]
        degradation_rate: [0.005, 0.005]        # fraction per year
        lifetime: 25                            # years (scalar)
        lead_time: 1                            # years of construction (default 0)
        maintenance_cost: [5.0, 5.0]            # $/MWh
        Availability: data/solar_cf.csv
    battery_technologies:
      li_ion:
        name: Li-ion storage
        invest_cost_power: [200000.0, 200000.0]   # $/MW
        invest_cost_energy: [150000.0, 150000.0]  # $/MWh
        invest_max_power: [100.0, 50.0]
        invest_max_capacity: [400.0, 200.0]
        min_duration_hours: 1.0
        max_duration_hours: 8.0
        efficiency_charge: [0.95, 0.95]
        efficiency_discharge: [0.95, 0.95]
        degradation_rate: [0.01, 0.01]
        lifetime: 15
```

A build enters service `lead_time` years after it is decided, and its cost is spent over those years; every investment of the table above can have a construction time ([Construction time](configuration.md#technologies-investment-candidates)). See the [Configuration Reference](../reference/config-reference.md) for every technology field.


### Cumulative Capacity

The capacity available in year \(y\) is the sum of:

1. **Existing units** still within their lifetime, derated as `rated × (1 - degradation_rate)^age` with `age = initial_age + (y - 1)`: a generator's power, a battery's charge and discharge power and its energy, as the operational dispatch derates them in the same year.
2. **Life-extended capacity** of existing units past their lifetime.
3. **Every earlier investment** still within its technology `lifetime`, derated as `(1 - degradation_rate)^(y - y_built)`: a technology's power, a battery technology's power and energy (its fixed O&M stays on the power built).

The model holds each year's built capacity in one variable, defined once from the investments and used by every representative-day hour of that year ([Capacity State Variables](../formulation/capacity-expansion.md#65-capacity-state-variables)). Long horizons with many nodes then stay solvable with interior-point solvers.

Every technology is further limited by its availability profile in each representative-day hour: the capacity factor of a renewable, the derates and scheduled outages of a dispatchable one (1 where it has no profile), as the generator it becomes in the dispatch.


### Investment Zones

The master decides each candidate once per node with room for it. Where many nodes of one area hold the same candidate with like data and no line between them is congested, those decisions are copies of one another: the cost of the plan does not depend on which of the nodes builds, the master grows with the number of nodes, and interior-point solvers slow down or stall on it. An **investment zone** groups such nodes: the master decides one build per candidate and zone and shares it among the zone's nodes by their build limits.

| Of a zone | Value |
|-----------|-------|
| Build limit | The sum of its nodes' limits; a zone at its limit fills every node to its own |
| Share of a node | Its limit over the zone's (of the build and of the output) |
| Availability profile, costs, efficiencies | The means of its nodes', weighted by their shares |

It is the rule by which PyPSA aggregates the generators of a cluster of buses. The network is not aggregated: each node receives its share on its own buses and the lines keep their limits, so the plan still sees congestion inside a zone. In the dispatch each node's share is a unit with that node's own profile.

Zones are given as a number, as lists, or both:

```yaml
master_problem:
  investment_zones: 12          # number of zones; 0 (default) = every node alone
systems:
  island:
    investment_zones:           # this system's zones by hand
      - [0, 1, 2]               # node indices (0-based) ...
      - [East, Far East]        # ... or node names
```

- **A number** (`master_problem.investment_zones`). The zones are shared among the synchronous areas of each system by their demand, at least one each, and the nodes of an area are grouped by k-means on their coordinates (`nodes.node_coordinates`) weighted by demand: the default clustering of PyPSA-Eur (`n_clusters`). `1` gives one zone per synchronous area and needs no coordinates. A myopic run forms the zones once, with the demand of its first year.
- **Lists** (`investment_zones` of a system). Each list is a zone, and a node in no list decides alone. The lists take the place of the automatic zones in that system; `[]` leaves it without zones.

In the Studio the number is among the master's global settings, and a system's own zones are set in two places. The system form has **Investment zones**: *Automatic* (no lists of its own: the zones the number forms), *No zones* (an empty list) or *By hand*. With *By hand*, the form of each node has **Investment zone**: *Alone*, one of the zones of the node's synchronous area, or *New zone*; several nodes selected in the tree take a zone together. The zones are numbered in a row, so a zone left without nodes gives its number to the next. The project is saved with one list of node names per zone (the index of a node whose name is missing or repeated). The nodes keep their zones while the system is in another mode, but only *By hand* writes them. The validation reports a zone that lies in two synchronous areas.

A zone stays inside one synchronous area (nodes joined by AC lines or transformers) of one system; a list that does not is an error. A DC line joins no areas, even though its MW are in `nodes.nodes_connections`: an entry of that matrix joins two nodes only when no line or transformer of the configuration joins them (a case given by its nodes alone). A candidate with room at only one node of a zone is decided there as before, and the virtual node of a [development zone](development-zones.md) joins no investment zone: it is a site the case defines by itself.

A zone gives up the choice among its nodes: the build lands on them in proportion to their limits, and inside the zone the master plans with the mean profile. More zones keep more of that choice. In the five-year plan of a 136-node case (132 of the nodes in one area) the master has 1.89 million variables per node, 1.24 million with 12 zones and 1.19 million with one zone per area; the plan costs 0.0002 % more with 12 zones and 0.05 % more with one zone per area.


---


## Retirement and Life Extension

| Unit type | Age in year \(y\) | In service while |
|-----------|-------------------|------------------|
| Existing generator / battery | `initial_age + (y - 1)`, or the year less its `in_service_year` | `0 ≤ age < life_time` |
| Technology investment | `y - y_built` | `age < lifetime` |

**Example:** a diesel generator with `initial_age: [10]` and `life_time: [30]` is in service in years 1 to 20. In year 21 its age reaches 30 and its base capacity drops out: the unit is retired, as the dispatch alone retires it, and pays its `decommissioning_cost`. From that year on the master's days hold nothing of it: no output, no reservoir (its inflow is not modelled any more) and, for a battery, no state of charge.

The same holds before a unit under construction enters service: with [`in_service_year`](configuration.md#units-under-construction) its age is negative until that year, and the plan has nothing of it.

**Life extension** is a choice. With `life_extension: true` on the system, or on the unit, the master may keep any part of a unit online from that year on, with a continuous variable up to its degraded capacity. A unit's own `life_extension` (`true` or `false`) overrides the system's, so the switch can be on for a few plants only, or on for all but a few:

```yaml
systems:
  my_system:
    life_extension: false          # the default: units retire at their life_time
    life_extension_cost_factor: 0.2
    generators:
      old_steam:
        life_extension: true       # this one may be kept
```

Life extension:

- costs `invest_cost × life_extension_cost_factor` per MW per year (default factor 0.20), using the existing unit's own `invest_cost`, or its candidate's where that is 0 (see below);
- can only decrease from one year to the next (capacity, once retired, does not come back);
- avoids the unit's `decommissioning_cost`, which is charged on the capacity that retires.

!!! note "Units with `invest_cost` 0"
    Existing units often have `invest_cost: [0.0]` (the Studio default). At a node where it is 0, life extension is priced with the investment cost of the unit's candidate: for a generator, the technology with the same `fuel` and `type` (the one named by the generator's `technology` field if several match, else the first in the configuration); for a battery, the battery technology named by its `technology` field, else the first battery technology (`invest_cost_power`). With no candidate the extension stays free, and a warning names the unit (`... extending its life is free in the master problem`); such a unit never retires in the master. Only the nodes where the unit has capacity count: a unit whose `invest_cost` is set at all of them takes no candidate's cost and gets no warning, whatever its `invest_cost` at the other nodes.

Technology investments are not life-extended: they leave the capacity sum when they reach `lifetime`.

!!! note "Why it is off unless asked for"
    An extendable unit adds one variable per year past its lifetime and one row per time step that ties its output to that variable. With one for every unit, on a 26-year master with 192 time steps per year and several hundred unit and bus pairs past their lifetime by the last year, those rows were 41 % of what HiGHS's presolve left and the master took twice the time it takes without them, for a plan that did not extend a single MW. The run logs how many units reach their lifetime within the horizon, and how many MW retire or may be kept. PyPSA retires a component at `build_year + lifetime` and GenX flags each resource (`Can_Retire`, `Can_Retrofit`); an extension there is a candidate of its own.

### NPV-based retirement

With the system setting `npv_retirement: true` (off by default), the run also retires existing units that do not pay for themselves. After the master solve, each existing generator and battery gets an NPV over the modelled years, from the plan itself:

- a generator earns `base_lcoe` ($/MWh) on the energy the master dispatched it on the representative days (scaled to the year), and pays what the master charges it: fuel (or the fuel price, with primary energy on), maintenance, CO2 price, start-ups, fixed O&M on its capacity in service, life extension and decommissioning;
- a battery earns `npv_annual_return_rate` × its power investment cost × its MW in service per year, and pays its fixed O&M, maintenance, throughput cost, life extension and decommissioning.

Units with an NPV below `npv_retirement_threshold` ($, default 0) are retired for the whole horizon: they leave the plan and the dispatch from the first year, pay no more fixed O&M and pay their `decommissioning_cost` once, in the first year. The master is then solved again, and the check repeats until no new unit falls below the threshold or after `npv_retirement_max_iterations` rounds (default 5). If a re-solve is not optimal (retiring the units made the master infeasible), curtails more above the annual curtailment limit (`max_curtailment_ratio`) than the plan before, or costs more in total than the plan before (the units' revenue at `base_lcoe` said they lose money, but replacing them costs more than they save), that round is undone with a warning naming its units and the reason, and the run continues with the last optimal plan. The total cost is the master's objective, which already holds the units' fixed O&M, life extension and decommissioning; in a myopic year it also counts the units' later years as their NPV values them. The log lists each round's retired units and their NPV, and the results file the `npv_retirements` group ([HDF5 Output Schema](../reference/hdf5-output-schema.md#npv_retirements)).

It works with every master mode: monolithic, Benders, stochastic (the NPV is the probability-weighted mean over the scenarios) and myopic (each year's master checks the original units it still has, valuing them over their remaining in-service years up to the end of the horizon with that year's operation held, an approximation; a unit retired one year stays retired). The formula is in [Capacity Expansion §9](../formulation/capacity-expansion.md#9-npv-based-iterative-retirement).

```yaml
systems:
  my_system:
    npv_retirement: true
    npv_retirement_max_iterations: 5
    npv_retirement_threshold: 0.0     # $
    base_lcoe: 93.0                   # $/MWh earned per MWh generated
    npv_annual_return_rate: 0.15      # battery revenue per year / power investment cost
```


---


## RE Targets and Policy Constraints


### RE Penetration Trajectory

The **RE share** (RE penetration) is renewable generation over total generation, energy-weighted over the year: the output of the generators and technologies of type `Renewable` over the output of all of them. Battery discharge is neither renewable nor generation. A share of 100 % means no fossil generation; since total generation includes the energy lost in lines and storage, a 100 % target asks for exactly that. A system linked to others counts its net imports with its generation ([below](#re-share-linked-systems)). The same definition holds for the target and bounds below, every master (perfect foresight, stochastic, MGA, Benders, myopic), the dispatch's RE target and results, the HDF5 `renewable_penetration` and the dashboard. Earlier versions measured the master's share on demand (renewable energy used over demand, which passed 100 % while fossil units ran: 102–105 % in one run), and the dispatch's annual share was the plain mean of its windows' shares.

The starting share \(\rho^{init}\) is always computed from the existing renewable generators the first year has in service and the first year of demand: per hour, the smaller of demand and the renewable output available (power in service × availability × scheduled outages; a renewable unit without an availability profile counts at full capacity, as in the dispatch), over the demand, which is the RE share when generation meets the demand. The power in service is the one the dispatch and the master's days give an existing unit: `rated_power` shrunk by `degradation_rate` at the unit's age, and nothing where the unit enters service after the first year or is past its `life_time`. A unit past its lifetime that the master may keep (`life_extension`) does not count either: keeping it is a decision of the plan. There is no configuration key for it.

The target is declared by year. `target_re_penetration_by_year` names the calendar years that have one; without it, `TARGET_RE_PENETRATION` is the target of the last planned year:

```yaml
systems:
  island:
    target_re_penetration_by_year:
      2030: 0.40
      2040: 0.70
      2050: 1.00
```

- In `perfect_foresight` mode only the years with a target are asked for it. The plan sees them all and chooses the share of every other year, within `MAX_ANNUAL_INCREMENT`: when to start building towards a target is a result, not an input. Nothing keeps the share of a named year in the years after it; name them as well to hold it.
- In `myopic` mode a year's model does not see the targets ahead, so each year's target \(\tau_y\) lies on the straight lines that join the starting share (year 0, the share before the first year's builds) and the named years, each yearly step clamped to `[MIN_ANNUAL_INCREMENT, MAX_ANNUAL_INCREMENT]` (defaults 0.01 and 0.10). Because of the clamp, the path can end **below** the target (large gap, small maximum step) or reach it early (small gap, larger minimum step), but no year is asked for more than the highest target. After the last named year nothing is asked.

A target is never above what `MAX_ANNUAL_INCREMENT` a year reaches from the starting share. A named year outside the planned years is not asked for (a later one still sets the line a myopic plan follows), and the run warns when none of a system's named years is planned. When any year is named, `TARGET_RE_PENETRATION` is not used.

With `TARGET_RE_PENETRATION: 0`, no named year and `MIN_ANNUAL_INCREMENT: 0` there is no target: the master builds no RE-target row, its RE share is free (it may fall below the starting share) and the dispatch gets no target. A minimum increment asks for its floor every year, with or without a target; with one, the floor stops at the highest target.

Earlier versions asked for the straight line in every year in `perfect_foresight` mode as well. To have it again, name each year with its share.

The target enters the model in these ways:

- In each year with a target \(\tau_y\), the renewable generation of each system (existing renewable generators plus renewable technologies, over the representative days scaled to the year) plus the energy missing must cover \(\tau_y\) × the system's total generation, and net imports from other systems, over the same days. The missing energy costs `FRE_penetration_loss` per MWh (100 \$/MWh by default, the dispatch's penalty), discounted like the year's other costs. Battery discharge does not count as renewable. The target is annual: a sunny day may make up for a cloudy one.
- `MIN_ANNUAL_INCREMENT` sets a floor: in year \(y\) the renewable generation plus the energy missing must also cover \(\rho^{init} + y \cdot\) `MIN_ANNUAL_INCREMENT` of the total generation, the missing energy paid at the same `FRE_penetration_loss`. The floor stops at the highest target the system names, or at 100 % without one. Earlier versions stopped it only at 100 %, so a system close to its target was asked for far more than the target.
- `MAX_ANNUAL_INCREMENT` caps the growth of the **actual** renewable generation, after curtailment, as a share of demand (as the master weights the year): each year's share may exceed the previous year's actual share by at most `MAX_ANNUAL_INCREMENT`, year 1 the starting share \(\rho^{init}\) (also usable renewable energy over demand). Demand is data, as the base of GenX's energy share requirement and of PyPSA-Earth's renewable share: on total generation, which the model decides, energy lost in the lines raised the cap and the master lost energy it did not need to. The RE target stays a share of total generation. With a 5 % starting share and the default 0.10, year 1 reaches at most 15 % and year 2 at most 25 %, however cheap renewables are; a year that grows less lowers the next year's cap. Renewable energy above the cap is curtailed: it does not count toward the share and pays `curtailment_cost` per MWh. When the existing renewables alone would pass the cap, curtailing them down to it is exempt from the curtailment limit (`max_curtailment_ratio`), so the excess costs `curtailment_cost`, not the value of lost load. Building renewables beyond the cap does not pay, because their energy would be lost (the exemption covers only the units that exist at the start of the year's master; in perfect foresight, those of the initial fleet). The cap never makes the model infeasible: renewable output that cannot be curtailed at all (a reservoir's minimum release, say) goes to a slack priced at VOLL (`loss_of_load`) per MWh, reported as `re_max_increment_s*_y*` by the master's diagnostics. Earlier versions priced all the excess at VOLL, which raised three years of one myopic run from about 2 G$ to 8–11 G$ each.
- The dispatch of each planned year holds the same cap, measured from the share of demand that the dispatch of the year before reached (the first year: \(\rho^{init}\)), and curtails the renewable energy above it at `curtailment_cost`. The log gives the cap and the share reached per year, and the results file keeps them ([RE-2](../formulation/operational-dispatch.md#re-2-growth-cap-of-the-renewable-share)). The year's RE target of the dispatch is never above the cap.

Neither bound makes the model infeasible, even with `MIN_ANNUAL_INCREMENT` above `MAX_ANNUAL_INCREMENT` (the floor's shortfall is then paid). Earlier versions applied both increments to a credited share (renewable energy plus the energy missing) that the model could set as low as it liked, so `MAX_ANNUAL_INCREMENT` never limited the renewable energy: a myopic run went from a 5 % share to 89 % in its first year.

With several systems, each system has its own targets and yearly increments (its own `target_re_penetration_by_year`, `TARGET_RE_PENETRATION`, `MIN_ANNUAL_INCREMENT` and `MAX_ANNUAL_INCREMENT`), its own shortfall and its own starting value, and the dispatch of each year asks each system its own target of the year. The RE share reported for each year is the achieved one, without the shortfall, per system and over all systems.

<a id="re-share-linked-systems"></a>**Systems linked to each other.** The share of a system is its renewable generation over its total generation plus what it imports from the other systems less what it exports to them, as Eurostat measures the renewable share of a country's electricity. Trade alone does not move the share: renewable energy counts in the system that generates it. Two consequences at high targets: a system that exports may burn fossil fuel up to what it exports and still reach 100 % (its share passes 100 % when it exports more than its fossil generation), and one that imports more than it exports cannot reach 100 %, even when the energy it takes is renewable. Over all the systems the net imports add up to zero, so the share of the whole run is renewable over total generation and never passes 100 %. Earlier versions measured each system's target on its own generation alone, so importing brought a system closer to its target, whatever the import was made from.

In `myopic` mode, each year is a one-year model. The floor is that of perfect foresight: year \(k\) of the run (counting from 0) must reach \(\rho^{init} + (k+1) \cdot\) `MIN_ANNUAL_INCREMENT` (at most the highest target; shortfalls are paid through `FRE_penetration_loss`), whatever earlier years reached. The cap is measured from the renewable share of demand the previous year actually achieved (clamped to [0, 1]; year 0 from \(\rho^{init}\)): year \(k\) reaches at most that share plus `MAX_ANNUAL_INCREMENT`.

```yaml
systems:
  island:
    TARGET_RE_PENETRATION: 0.8
    MIN_ANNUAL_INCREMENT: 0.01
    MAX_ANNUAL_INCREMENT: 0.10
    discount_rate: 0.05
    life_extension_cost_factor: 0.2
    max_annual_investment: 20000000000.0
    budget_scope: investment
    planning_reserve: false   # true: capacity adequacy with reserve_margin
    reserve_margin: 1.15
    penalties:
      FRE_penetration_loss: 100.0
```


### Capacity Adequacy

The master's representative and critical days decide how much capacity the plan builds: the critical days are the scarcest of the year, each stands for the days most like it, and what the plan does not serve on them costs `loss_of_load`. The capacity adequacy rule adds a requirement on top of them, for a plan that must meet an imposed margin. It is off by default (`planning_reserve: false`): the master then has no row and no shortfall variable for it. The run warns when a configuration sets `storage_firm_hours` or a `reserve_margin` that the plan does not read. The Studio has the switch in the system's settings (**Planning Reserve**).

In a 136-node case planned over 26 years, a margin of 1.15 raised the investment from 39.9 to 48.4 thousand M$. In a year in which the annual budget no longer limited the plan, load shedding in the dispatch went from 11.7 to 9.5 GWh, for 644 M$ more a year. What the rule buys is room for what the days do not hold, such as a higher demand than the one planned for. When a plan sheds load the user did not expect, look first at the annual budget (`max_annual_investment`): in an earlier year of the same case, planned without the rule, the dispatch shed 258 GWh with the budget and 2 GWh without it.

With `planning_reserve: true`, for each node and year, firm capacity must cover the year's peak demand × `reserve_margin` (default 1.15). Firm capacity counts existing generators, life-extended capacity, technology investments and the power of existing and new batteries, each at its firm share: variable renewables (sun, wind, ocean, run-of-river hydro) at their **capacity credit**, the minimum of their availability profile (so solar contributes nothing); every other unit (thermal, biomass, reservoir hydro, storage) at its **mean availability over the node's peak period**, the top 10 % demand steps of the year, so derates, outages and seasonal availability count. The availability includes the unit's `risk_coefficient`. A unit without an availability profile counts fully, × that coefficient.

A battery counts at most the power its energy can sustain over the critical period: **min(power, usable energy / H)**, with usable energy = energy capacity × `max_DoD` × `efficiency_discharge`. This holds for existing batteries, life-extended ones (at their energy-to-power ratio) and the batteries the master builds from every battery technology (a firm-power variable bounded by the power built and by the usable energy built / H, both in service that year). H is `master_problem.storage_firm_hours`; by default it is derived from the data: the longest stretch of a critical day without solar (the steps where the profiles that are dark at the same hour on at least 90 % of days give at most 1 % of their peak, read cyclically through the day). Without a solar profile it is the longest stretch of a critical day whose renewable supply (scaled to the annual demand) stays below the demand; without renewable profiles, 4 h. The log gives H. In one case H is 13 h (the winter night), so a 4-hour battery counts 31 % of its power and the master builds the firm capacity the night needs. Earlier versions counted every battery at its full power whatever its duration, so a short battery covered a long low-renewable night on paper. Net imports from neighbouring nodes also count, up to the transfer capacity between them (existing lines plus transfer investment), so a node can rely on a neighbour's surplus. A slack keeps the model feasible; each MW of it costs `loss_of_load` × the hours of that peak period, more than any firm capacity.


### CO₂

The representative-day operating cost charges `co2_cost` ($/t) times the emission factor of each unit's fuel (`fuels.<name>.emission_factor`, t per MWh of fuel) divided by the unit's `eff_at_rated`, on generator and technology output, as the dispatch does. A carbon price therefore steers investment towards lower-emission units.

When `co2_budget` is enabled, the master also holds each year's emissions within the annual budget, as the dispatch does: the emissions of the representative days, scaled to the year like their cost, may exceed it only at `penalties.co2_budget_violation` per tonne. In a multi-system run each system has its own budget and penalty over its own nodes.

### Converters, link flow costs and start-ups

AC/DC and frequency converters carry power between their nodes in the representative days, within their rated power plus what the master builds. A converter with `invest_max_power` > 0 can be expanded at `invest_cost` ($/MW, plus `fixed_cost` $/MW/year); the MW built are added to its `rated_power_mva` in the dispatch from the year they are built. The converters' `variable_cost` is charged on the power they carry.

An inter-system link with `cost_per_mw_km` charges `distance_km` × `cost_per_mw_km` per MWh it carries in the master's representative days.

With `use_uc_in_dispatch: true` the master also models start-ups, as a linear relaxation: each thermal or hydro unit with a start-up cost or a minimum power has an online capacity between 0 and its capacity, its output stays between `min_power` × that capacity and the capacity, and bringing the whole unit online costs one `start_up_cost`. Minimum up and down times are left to the dispatch. With economic dispatch (the default) neither the dispatch nor the master charges start-ups.


---


## Configuration

```yaml
master_problem:
  planning_mode: perfect_foresight   # perfect_foresight | myopic
  solver_method: monolithic          # monolithic | benders
  representative_days: 5
  min_day_separation: 5              # days
  critical_days: 3                   # lowest-renewable days, 0 = none
  storage_firm_hours: null           # null = derived from the data
  investment_zones: 0                # zones of nodes decided together, 0 = per node
  use_tsam: false
  tsam_num_periods: 10
  tsam_method: kmedoids              # kmedoids | kmeans
  tsam_inter_period_linking: true
  use_uc_in_dispatch: false
  stochastic: false
  benders_max_iterations: 50
  benders_tolerance: 0.0001
  benders_processes: 0               # 0 = as many as CPU threads, 1 = no extra process
  solver_options: {}                 # merged over solver.options, masters only
  mga:
    enabled: false
    method: mga                      # mga | spores
    objectives: []                   # SPORES only
    num_alternatives: 10             # MGA loop, or SPORES capacity_scores
    slack_fraction: 0.05
    investment_threshold: 0.1
    scoring_algorithm: evolving_average  # SPORES capacity_scores: or relative_deployment
temporal:
  investment_resolution: 8760        # hours per investment period
```

### Key Parameters

| Parameter | Default | Effect |
|-----------|---------|--------|
| `planning_mode` | `perfect_foresight` | `perfect_foresight` or `myopic` (see [Planning Mode](#planning-mode)) |
| `solver_method` | `monolithic` | `monolithic` or `benders` |
| `representative_days` | 5 | Days per year (the peak day plus days matching the year's demand and renewable energy). Ignored when `use_tsam: true` |
| `min_day_separation` | 5 | Minimum distance, in **days**, between selected representative days, and between critical days |
| `critical_days` | 3 | Days with the largest net load (lowest renewable supply against demand) modelled besides the representative days or TSAM periods, each standing for the days of the year most like it (see [Critical Days](#critical-days)). 0 disables them |
| `storage_firm_hours` | null | Hours a battery must sustain to count as firm power in the capacity adequacy: it counts min(power, usable energy / hours). null = the longest stretch without solar on the critical days |
| `investment_zones` | 0 | Number of [investment zones](#investment-zones): groups of nodes whose candidates are decided together. 0 = every node alone. A system's own `investment_zones` lists take their place there |
| `use_tsam` | false | Cluster days instead of the default selection |
| `tsam_num_periods` | 10 | Number of clustered representative days per year (2 to 365) |
| `tsam_method` | `kmedoids` | `kmedoids` or `kmeans` |
| `tsam_inter_period_linking` | true | Seasonal storage: the levels of batteries (existing and candidate) and reservoirs carried through every day of the year across the clustered days (Kotzur et al. 2018); `inter_period_linking: false` leaves a battery or battery technology out |
| `use_uc_in_dispatch` | false | Run the operational windows of a development run as unit commitment (binary on/off, start-up costs, minimum up/down times) instead of economic dispatch. Slower, more realistic operating cost. The master then models start-ups too, as a linear relaxation |
| `stochastic` | false | Scenario-weighted objective (see [Stochastic Mode](#stochastic-mode)) |
| `benders_max_iterations` | 50 | Benders only |
| `benders_tolerance` | 1e-4 | Benders only: relative gap for convergence |
| `benders_processes` | 0 | Benders only: processes that solve the day subproblems at the same time. 0 = as many as CPU threads (at most one per day subproblem), 1 = none besides the run's own |
| `solver_options` | `{}` | Solver options for the master solves only (Benders subproblems included), merged over `solver.options`; the dispatch keeps `solver.options`. With HiGHS and no LP method set, the monolithic master runs interior point on the augmented system, without crossover. With Gurobi and no method set, the monolithic master runs barrier without crossover. See [Large LP Master Problems](solver-guide.md#large-lp-master-problems) |
| `mga.enabled` | false | Generate near-optimal alternatives |
| `mga.method` | `mga` | `mga` runs the HSJ loop \(K\) times; `spores` solves the declared objectives in turn |
| `mga.slack_fraction` | 0.05 | Accept alternatives up to 5 % more expensive than the optimum (0 to 0.5) |
| `mga.num_alternatives` | 10 | Alternatives of the MGA loop, or of the SPORES objective `capacity_scores` (1 to 100) |
| `mga.objectives` | `[]` | SPORES objectives, see [SporesObjective](../api/config-schema.md#sporesobjective). Must be non-empty for SPORES and empty for MGA |
| `mga.scoring_algorithm` | `evolving_average` | Scores of `capacity_scores`: `evolving_average` or `relative_deployment` (see [Capacity Expansion § 15.11](../formulation/capacity-expansion.md#1511-spores-scores-objective)) |

The system-level keys that shape the plan (`TARGET_RE_PENETRATION`, `MIN_ANNUAL_INCREMENT`, `MAX_ANNUAL_INCREMENT`, `discount_rate`, `life_extension_cost_factor`, `max_annual_investment`, `budget_scope`, `reserve_margin`) are described in the [Configuration guide](configuration.md); the NPV-based retirement keys [above](#npv-based-retirement) and in the [Configuration Reference](../reference/config-reference.md).


### Demand Seen by the Master

The master reads the same demand file as operational dispatch, one 8,760-hour block per year (see [Demand Data](demand-data.md)). If the file holds fewer years than the horizon, the first year is repeated. The master uses these values unchanged (plus the EV charging demand when EVs are defined), in both planning modes, so it plans for the same demand the dispatch serves.


---


## Interpreting Results

The master's decisions show up in the yearly results that operational dispatch writes to the HDF5 file:

- Technology investments become extra units named `inv_<technology key>` (display name "Investment &lt;name&gt;"). They appear in each year's generation and storage results alongside the existing units.
- Each year group `detailed_results/year_<YYYY>_threshold_0` carries the attributes `master_re_target` (the master's RE path for that year) and `renewable_penetration` (what dispatch achieved).
- In `perfect_foresight` mode with the monolithic solver and without MGA, setting the environment variable `ESFEX_MASTER_DEBUG_LP=1` writes the master LP to `<output>/logs/master_problem_debug.lp` for inspection. It is not written otherwise. With the default quadratic line losses the solve updates the model until the lines lose what their flows do, and the file holds its last LP, whose optimum is the plan. If the solve fails, or needs no update, it is the master as built.

See [Results Export](results-export.md) and the [HDF5 Output Schema](../reference/hdf5-output-schema.md) for the file layout.

### The master's own operation

The master's plan, costs, RE share and curtailment limit come from its operation on the days it models, not from the hourly dispatch. The results file keeps that operation under [`master/`](../reference/hdf5-output-schema.md#master), also in a `master_only` run: per year, the same groups as the dispatch (`generation/` with the candidate technologies as `Investment <name>`, `battery_charge/`, `battery_discharge/`, `battery_soc/`, `reservoir_level/`, `reservoir_spillage/`, `reservoir_pump/`, and `curtailment`, `loss_load`, `demand`), shape `(nodes, steps)` with the year's days one after another. `master/days/` gives each day's date, kind (representative, critical or TSAM period) and weight, the days of the year it stands for: a year's energy is the sum over steps of value × weight × `resolution_hours`. From Python, `Orchestrator.master_solution["operation"]` holds the same arrays after `run(master_only=True)`. Comparing it with the dispatch shows where the master's days miss the year: load shed or curtailment in the dispatch that the master's days do not have. Benders and MGA runs do not write it.


### What to Look For

| Indicator | Healthy | Problematic |
|-----------|---------|-------------|
| Investment timing | Spread across years | Everything in year 1: check costs, `discount_rate` and the RE path |
| RE share vs. `master_re_target` | Close to the path | Far below: `FRE_penetration_loss` may be too low, or `invest_max_power` too tight |
| Load shedding in dispatch | Zero or minimal | Significant: check whether the annual budget binds, then more representative days, or more candidate capacity |
| Old units never retiring | Expected only with `life_extension` on and a cheap extension | Check existing units' `invest_cost` (life extension is free when it is 0) |
| Capacity missing from the first year | Units past their `life_time` retire unless they may be extended | Read the run's "Life extension" log line; set `life_extension: true` on the system or the unit, or correct `initial_age` / `life_time` |
| Solve time | Seconds to minutes | Hours: fewer representative days or a coarser `resolution_hours` |

### Why did the master build this? Binding constraints and duals

After each master solve the run records which constraint families bind, what they cost at the margin (their duals) and which slack or penalty variables the plan pays for, without debug flags or an LP export. A few INFO lines in the log sum it up (one set per year in a myopic run):

```
Master 2030 binding: RE target (41 $/MWh); Annual budget (investment) (10 $/$, at its penalty); Technology build limit (182,000 $/MW)
Master 2030 operation binding: Technology capacity (hourly) 96/240 rows (max 43,800 $/MW)
Master 2030 paid slacks: Budget overrun $11,000,000 at 10 $/$ ($110,000,000)
Master 2030 not binding: CO2 budget, Capacity adequacy (reserve margin), Curtailment cap
```

Each line shows its first four items and ends with `(+N more)` when there are more: the paid slacks by cost, the operation families by the rows that bind. The full record is in the results file under [`/diagnostics/master`](../reference/hdf5-output-schema.md#diagnosticsmaster), per year: per constraint family how many rows bind and the largest and summed dual, the rows with the largest duals by name, and the paid slacks with their amount, price and cost. Read it with `esfex.io.master_diagnostics.read_master_diagnostics(path)`.

How to read it:

- **A dual is the cost of tightening the constraint by one unit**, in $ of that year: what the plan would save if the RE target were 1 MWh lower, the budget $1 higher, the build limit 1 MW higher. Zero means the constraint does not shape the plan (it may still be met exactly).
- **"at its penalty"** marks a family whose slack is paid: the constraint could not be met by building or operating, and its dual equals its penalty (`FRE_penetration_loss` for the RE target, 10 $/$ for the budget, VOLL × peak hours for adequacy, 10⁴ $/MWh or more for the curtailment cap, the group's `co2_budget_violation_penalty`). A shortfall here is a case limit, not a solver problem: raise the build limits or relax the target to remove it.
- **An RE target dual below its penalty** is the extra cost per MWh of renewable energy the target forces on the least-cost plan; the budget's dual is how much a dollar more of budget would save.
- **Build limits that bind** (`invest_max_power`, node limits, storage duration bounds) mean the master wanted more of that technology there; their dual is the value of one more MW.
- **Operation families** (hourly capacity, reserves, storage) bind on the representative days; their duals carry the days' weight, so they are per MW over the year.
- **An interior-point solution** (HiGHS's default for the master, or barrier without crossover) leaves a small dual on every row and a small value in every slack. A row counts as priced when its dual is at least its slack, and a slack as paid when its value is above its reduced cost and its cost above 1e-8 of the objective: the rule by which HiGHS's interior point drops its last iterate to a complementary solution. A constraint that is tight with nothing to price (a storage limit where no storage is built) has a range of valid duals: the simplex reports zero and the interior point a value inside the range, so more families can show as binding.
- **The log line sums the slacks of one kind and year** (the nodes that can carry an adequacy shortfall share it in an interior-point solution); the results file keeps one row per slack.

The record is written for the monolithic master (perfect foresight and myopic, deterministic or stochastic), not for Benders or MGA/SPORES runs. A master with integer variables has no duals: it reports the tight rows only. Every row has a name, so the power balance (`power_balance`) and the line capacities (`line_capacity`) are families of their own; perfect foresight puts the rows whose names carry no year (the representative days' operation, horizon-wide limits) in a group `all`. The families and their catalogue codes are listed in the [Constraint Catalog](../reference/constraint-catalog.md#families-in-the-binding-report).


---


## Connection to Operational Dispatch

For each year of the horizon:

1. The master's cumulative capacity for that year (existing units after retirement, degradation and life extension, plus investments) replaces the units' `rated_power`.
2. Technology and battery-technology investments are added as `inv_<key>` units at the buses where they were built. Transmission investments are added to line capacity.
3. Operational dispatch solves the year in rolling-horizon windows as economic dispatch, or as unit commitment with `use_uc_in_dispatch: true`. See the [Configuration guide](configuration.md) for `temporal` settings.
4. The master's RE target for the year becomes the dispatch RE target, capped at what the installed capacity can deliver. A year without a target gets no RE constraint. (Without a master, in `economic_dispatch` and `unit_commitment` runs, the dispatch applies no RE target at all.)

The representative-day cost is an estimate, so dispatch costs differ from it. If dispatch sheds load that the master did not anticipate, increase `representative_days` or switch to TSAM.


---


## MGA and SPORES

When `mga.enabled` is `true` (perfect foresight only), the solver first finds the cost-optimal solution \(C^*\) and adds the constraint \(Z \leq C^* \times (1 + \text{slack\_fraction})\). What it does next depends on `mga.method`:

- **`method: mga`** (default): runs the **Hop-Skip-Jump (HSJ)** loop `num_alternatives` times. Each iteration minimises the builds, each weighted by the number of earlier plans (the cost-optimal one first) that built more than `investment_threshold` MW of it.
- **`method: spores`**: runs the [SPORES](../api/config-schema.md#sporesobjective) sweep, solving the declared objectives in turn. `capacity_scores` is the SPORES loop of Lombardi et al.: `num_alternatives` alternatives, each minimising the builds weighted by scores computed from the plans before it (`scoring_algorithm`: `evolving_average` or `relative_deployment`). `min_total_build` and `hsj_diversity` give one alternative each.

MGA builds its own deterministic monolithic model, so `solver_method` and `stochastic` do not apply to it; the investment custom constraints do. Alternative 0 is always the cost-optimal solution and is the one used for operational dispatch. Results are exported under `/mga/` in the system HDF5 file, with `attrs["method"]` at the root, a per-alternative `attrs["objective"]` carrying the objective tag, and per-alternative `attrs["gini_nodes"]` and `attrs["gini_technologies"]`: the Gini coefficients of the alternative's builds among the nodes (weighted by demand) and among the technologies.

Typical use cases:

- **Identifying robust decisions**: technologies that appear in every alternative are robust; those that vary are interchangeable.
- **Stakeholder engagement**: presenting a range of options rather than a single "optimal" answer.
- **Targeted questions** (SPORES only): `min_total_build` gives the smallest near-optimal portfolio.

For the LP formulation see [Capacity Expansion § 15](../formulation/capacity-expansion.md#15-mgaspores-near-optimal-alternative-exploration); for a step-by-step tutorial see [Near-Optimal Alternatives](../tutorials/mga.md).


---


## Stochastic Mode

`stochastic: true` takes effect only when the first system defines `stochastic_scenarios`. Their probabilities must sum to 1 (the loader rejects a sum that is off by more than 0.01). With no scenarios, the run logs a warning and falls back to the deterministic master. Each scenario is a set of scalar multipliers on investment costs (`invest_cost_renewables`, `invest_cost_conventional`, `invest_cost_storage`, `bat_invest_cost_power`, `bat_invest_cost_capacity`, `invest_cost_transmission`), decommissioning costs (`gen_decommissioning_cost`, `bat_decommissioning_cost`), operating costs (`fuel_cost`, `fuel_price_growth`, `gen_fixed_cost`, `maintenance_cost`, `carbon_price`), penalties (`penalty_loss_of_load`, `penalty_loss_of_reserve`, `penalty_curtailment`, `penalty_fre_penetration`, `penalty_co2_budget_violation`), battery maintenance alone (`bat_maintenance_cost`), start-ups (`gen_start_up_cost`), converters (`converter_invest_cost`, `converter_variable_cost`), the flow cost of inter-system links (`transmission_cost_per_mw_km`), the fuel chain and electrolyzers when primary energy is on (`fuel_import_cost`, `fuel_transport_cost`, `fuel_storage_invest_cost`, `penalty_loss_of_fuel_supply`, `electrolyzer_invest_cost`, `electrolyzer_fixed_cost`, `electrolyzer_variable_cost`, `electrolyzer_water_cost`), `demand_growth` and `discount_rate`; see the [ScenarioMultipliers reference](../reference/config-reference.md#scenariomultipliers). A multiplier other than 1 whose term this configuration lacks (`gen_start_up_cost` without `use_uc_in_dispatch`, the fuel and electrolyzer keys with primary energy off, `transmission_cost_per_mw_km` with no line or electrical inter-system link carrying a `cost_per_mw_km`) has no effect; the loader logs a warning for each.

It is a two-stage problem. The investment plan is common to all scenarios. Each scenario has its own representative-day dispatch, built on its own demand (`demand_growth` is an annual factor: 1.02 = +2 %/year) and operating costs. The objective is the probability-weighted cost over the scenarios, each with its own investment-cost multipliers and discount rate. The master grows roughly in proportion to the number of scenarios. The operational dispatch that follows runs on the base case. Stochastic mode needs `solver_method: monolithic`. See [Stochastic Programming](../formulation/stochastic-programming.md) and the [Stochastic Tutorial](../tutorials/stochastic.md).


---


## Performance Tips

| Issue | Solution |
|-------|----------|
| Solve time too long | Reduce `representative_days` (for example from 10 to 5) |
| Memory exceeded | Shorten the horizon, coarsen `temporal.resolution_hours`, or use longer investment periods (`temporal.investment_resolution`) |
| Too many investment candidates | Set `invest_max_power` to 0 at nodes where a technology cannot be built |
| Many nodes with the same candidates in one area (the master is large, or the interior point stalls) | Group them with `master_problem.investment_zones` (see [Investment Zones](#investment-zones)) |
| Solver numerical issues | Reduce large penalty coefficients (for example `FRE_penetration_loss`, `LOSS_OF_LOAD`) |
| Inaccurate operational cost estimates | Increase `representative_days` to 7 to 10, or use TSAM |
| Investments all in year 1 | Check that `discount_rate` and technology costs are realistic |
| No investments despite need | Check that `invest_max_power > 0` for the candidate technologies and that their costs are not unrealistically high |


---


## Further Reading

- [Mathematical Formulation](../formulation/capacity-expansion.md): constraint-by-constraint specification
- [Configuration guide](configuration.md) and [Configuration Reference](../reference/config-reference.md): all YAML fields
- [Stochastic Tutorial](../tutorials/stochastic.md): scenario-based planning
- [MGA/SPORES Formulation](../formulation/capacity-expansion.md#15-mgaspores-near-optimal-alternative-exploration): mathematical details of near-optimal exploration
- [Solver Guide](solver-guide.md): solver selection and performance tuning
