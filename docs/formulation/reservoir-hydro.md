# Reservoir Hydropower

The reservoir hydropower model gives hydroelectric generators an explicit water-energy budget instead of treating them as firm capacity. It is implemented in `add_reservoir_constraints!` (`power_system.jl`) and is shared by both the operational dispatch and the capacity-expansion master problem.

---


## 1. Overview


A generator becomes a reservoir unit when `reservoir_capacity` is non-zero at one or more nodes. Its energy is then tracked as a stored "bucket" (MWh-equivalent): generation draws the reservoir down, inflow and pumping fill it, and spillage and evaporation are losses. Reservoir hydro is therefore **energy-limited**, not firm — a key correction over treating must-run renewables as always-available capacity.

In unit commitment a hydro unit is dispatchable and holds reserve, but it is **not committed**: it has no on/off status, and its `min_power`, start-up cost and minimum up/down times are not applied (see [GEN-1](operational-dispatch.md#gen-1-generator-capacity-limits)). The minimum it must respect is the release `reservoir_min_release` below, which generation or spillage can meet.

The model supports six behaviours, each independently optional:

1. **Water-energy budget** — the core balance, always active for a reservoir unit.
2. **Minimum environmental flow** — a mandatory ecological release floor.
3. **Seasonal storage** — water carried across the year between representative periods (via TSAM inter-period linking).
4. **Hydraulic cascade** — an upstream unit's release feeds a downstream reservoir.
5. **Head dependence** — a depleted reservoir delivers less peak power.
6. **Mid-term schedule** — in rolling-horizon dispatch, the level each window must reach comes from the year solved once on daily steps (or on the step the user sets).

All constraints are linear, so the model remains an LP (no integers, no bilinear terms).

---


## 2. Decision Variables

Per reservoir generator \(g\), node \(b\), and time step \(t\):

| Variable | Domain | Units | Description | Julia name |
|----------|--------|-------|-------------|------------|
| \(L_{g,b,t}\) | \(\mathbb{R}_+\) | MWh-eq | Reservoir storage level, \(t = 1\ldots H{+}1\) | `reservoir_level[g,b,t]` |
| \(P_{g,b,t}\) | \(\mathbb{R}_+\) | MW | Turbined generation | `gen_output[g,b,t]` |
| \(S_{g,b,t}\) | \(\mathbb{R}_+\) | MW-eq | Spillage (release without generation) | `reservoir_spillage[g,b,t]` |
| \(U_{g,b,t}\) | \(\mathbb{R}_+\) | MW | Pump-back power (charging the reservoir) | `reservoir_pump[g,b,t]` |

Parameters: reservoir capacity \(C\), turbine efficiency \(\eta\), pump efficiency \(\eta_p\), evaporation rate per hour \(\rho\), inflow \(W_t\) (MW-eq, read from `reservoir_inflow_file` as given, not clipped; averaged over the step), step length \(\Delta t\) (h, `temporal.resolution_hours`), minimum/maximum level fractions \(\ell^{\min},\ell^{\max}\), initial fraction \(\ell^0\), minimum release \(R^{\min}\), head-min factor \(\phi\), cascade delay \(\tau\), and rated power \(\bar P\).

---


## 3. Constraints

### HYD-1: Water balance

The reservoir level evolves by inflow (natural + cascade), turbining, pumping, spillage and evaporation. The level is an energy (MWh-eq) and the flows are rates (MW-eq), so a step moves the level by the flows times its hours, and keeps \((1-\rho)^{\Delta t}\) of it:

\[
L_{g,b,t+1} = L_{g,b,t}\,(1-\rho)^{\Delta t} + \Delta t \left( W_{g,b,t} + \Phi_{g,b,t} - \frac{P_{g,b,t}}{\eta} + \eta_p\,U_{g,b,t} - S_{g,b,t} \right)
\]

where \(\Phi_{g,b,t}\) is the cascade inflow (HYD-5, zero for a unit with no upstream feeders). Constraint `res_dynamics_g{g}_b{b}_t{t}`.

### HYD-2: Level band

\[
\ell^{\min} C \le L_{g,b,t+1} \le \ell^{\max} C
\]

Pumping is bounded by the pump capacity. A bus without pump capacity has no pump variable, and a unit with `reservoir_spillage_allowed` false has no spillage variable. Constraints `res_min_level_*`, `res_max_level_*`, `res_pump_limit_*`. In the dispatch's `development` mode the capacity \(C\) in the level band includes a reservoir investment variable bounded by `reservoir_invest_max` (`res_invest_limit_*`). In the master, \(C\) includes the reservoir capacity built up to that year (§4).

### HYD-3: Boundary condition

In the dispatch the starting level is fixed, \(L_{g,b,1} = L^{0}_{g,b}\) (`res_initial_*`): \(L^0_{g,b} = \ell^0 C\) in the first window of a year; in rolling-horizon dispatch, later windows start from the level at the end of the previous window's last kept step.

The end level depends on what the model spans:

- **A year solved as one window** (`use_rolling_horizon: false`) and **the mid-term run** (HYD-7) are **cyclic**: the end level returns to the start, within `soc_end_tolerance` \(\epsilon\),

    \[
    (1-\epsilon)\,L^{0}_{g,b} \le L_{g,b,H+1} \le (1+\epsilon)\,L^{0}_{g,b}
    \]

    Constraints `res_end_lower_*`, `res_end_upper_*`.

- **A representative day of the master** ends exactly at the level it starts with, and the model chooses that level for each day, within the level band, as GenX does for its reservoirs:

    \[
    L_{g,b,H+1} = L_{g,b,1}
    \]

    Constraint `res_cyclic_*`. Closing the day creates no water, whatever the weight of the day; \(\ell^0\) plays no part. With head dependence (HYD-6) the model can hold the reservoir full on every day, so the master may count on more head than the dispatch finds; the seasonal storage below ties the head to the level the year gives.

- **A rolling window** ends at or above the level the year's mid-term schedule has at its last step (HYD-7). The cyclic band does not apply: relative to the window's start, it kept an empty reservoir empty and let no water pass from one season to the next.

- With **seasonal storage** enabled in the master (see §4), the cyclic closure is replaced: the period starts at a free level and ends at that level (less its evaporation) plus the period's change (`res_end_seasonal_*`), which an inter-day level carries through the year, so water is carried across periods rather than reset each one.

### HYD-4: Minimum environmental flow

When `reservoir_min_release` \(R^{\min} > 0\), the water leaving the reservoir (turbined and/or spilled) must meet the mandatory downstream flow:

\[
\frac{P_{g,b,t}}{\eta} + S_{g,b,t} \ge R^{\min}
\]

Constraint `res_min_release_g{g}_b{b}_t{t}`.

### HYD-5: Hydraulic cascade

Let \(\mathcal{U}(g)\) be the reservoirs that discharge into \(g\), each with travel delay \(\tau_u\) in steps (`cascade_delay_hours` over the step length, rounded to whole steps). The cascade inflow injected into \(g\)'s primary node is the upstream release (turbined + spilled), shifted by the delay:

\[
\Phi_{g,b,t} = \sum_{u \in \mathcal{U}(g)} \left( \frac{P_{u,t-\tau_u}}{\eta_u} + S_{u,t-\tau_u} \right), \qquad t - \tau_u \ge 1
\]

Releases scheduled before the period start (\(t - \tau_u < 1\)) are outside the window and not carried in.

### HYD-6: Head-dependent power limit

When `reservoir_head_min_factor` \(\phi < 1\), a low reservoir has low head and cannot reach nameplate power. The available output scales linearly with the fill level, from \(\phi\,\bar P\) at the minimum level to \(\bar P\) at the maximum:

\[
P_{g,b,t} \le \bar P\left( \phi + (1-\phi)\,\frac{L_{g,b,t} - \ell^{\min} C}{(\ell^{\max} - \ell^{\min})\,C} \right)
\]

Constraint `res_head_limit_g{g}_b{b}_t{t}`. Evaluated at the start-of-step level \(L_{g,b,t}\), this bound is linear in the level variable — the tractable piecewise-linear treatment of head dependence. In the master, \(C\) in the numerator (the minimum level) is the in-service capacity, existing plus built; the span in the denominator keeps the existing capacity, since a built capacity there would make the bound nonlinear. The fraction is then exact at the minimum level of an enlarged reservoir and overstates the head above it (it reaches 1 before the top, where \(\bar P\) binds anyway). The dispatch receives the master's builds as existing capacity, so its span is the in-service one.

### HYD-7: Mid-term schedule (rolling horizon)

A window of a day or two cannot see the dry season, so nothing in it gives water kept for later a value. When the dispatch runs in rolling windows and the system has a reservoir (or the year a growth cap of the renewable share or an operating budget, which the windows take from the same run, [RE-2](operational-dispatch.md#re-2-growth-cap-of-the-renewable-share) and [COST-1](operational-dispatch.md#cost-1-operating-budget-of-the-window)), each year is therefore solved once before its windows, as a single linear program with perfect foresight: the whole year on steps of `temporal.mid_term_resolution_hours` (24 h by default: demand, availability and inflow averaged over each day), as an economic dispatch without unit commitment, N-1 security or the fuel supply chain, with the reservoirs cyclic over the year (HYD-3). It holds the year's RE target as the windows will, one row over the steps of each window ([RE-1](operational-dispatch.md#re-1-system-wide-renewable-penetration-target)), the growth cap as one row of the year's energy and, without the fuel supply chain, the operating budget as one row of the year's spending. Its network is the linear one of the [DC formulation](dc-power-flow.md), also when `power_flow_mode` is an AC-OPF formulation for the windows: the schedule decides on which days water is worth using, on means of a day, and voltages and reactive power belong to the hourly windows. With a solver that only the AC formulations use (`ipopt`, `clarabel`, `scs`) the mid-term run is solved with HiGHS, with the same `threads`, `time_limit` and `gap`. This is the mid-term scheduling of Dispa-SET [**[89]**](../reference/bibliography.md#ref89), a linear program with the trade limits between zones as its network. The reservoir levels of that run, \(\hat L_{g,b}(h)\), linear between its points, are the schedule the windows follow. Each window ends, look-ahead included, at or above the scheduled level of its last hour \(h^{\text{end}}\):

\[
L_{g,b,H+1} + s^{\text{res}}_{g,b} \ge \min\!\left(\hat L_{g,b}(h^{\text{end}}),\ \ell^{\max} C\right), \qquad s^{\text{res}}_{g,b} \ge 0
\]

The shortfall \(s^{\text{res}}\) costs \(0.1 \cdot C^{\text{LOL}} / \Delta t\) per MWh-eq, as the batteries' year-end floor ([BAT-5](operational-dispatch.md#bat-5-end-of-year-soc-floor)): above any generation cost, so a window holds the schedule with its other units, and below load shedding, so load is never shed to hold it and a level the window cannot reach leaves it feasible. It is reported in the cost breakdown's `soc_violation_cost`. Constraint `res_end_target_g{g}_b{b}`, variable `res_end_short_g{g}_b{b}`; no row where the scheduled level is zero. The next window still starts from the level at the end of the kept steps.

The scheduled level is absolute, not relative to the window's start: a window that starts empty refills when the schedule rises, and the level does not drift from window to window. On the default daily step the mid-term run sees daily averages, so a need within a day (an evening peak above what the other units cover) is not in its schedule; the windows then meet it with other units rather than fall below the scheduled level. A shorter `mid_term_resolution_hours` puts that need in the schedule: at the dispatch's own step (`1` for an hourly dispatch) the mid-term run is the year's economic dispatch solved as one model, and as large as it. The step is counted in whole steps of `resolution_hours`, never below one, and a horizon shorter than two steps keeps two. A year solved as one window needs no schedule and has none. If the mid-term run does not solve, a warning is logged and the windows keep the cyclic band of HYD-3 (and take the energy of a growth cap in their order, and share an operating budget by their demand).

---


## 4. Master-Problem Integration

In the capacity-expansion master problem the same balance (HYD-1–HYD-6) is enforced inside every representative-day subproblem, so investment decisions see hydro as an energy-limited resource rather than firm MW. Each representative day (TSAM period, Benders subproblem) uses the inflow \(W_t\) of its own hours, like the availability profiles.

**Reservoir investment.** Where a unit has a reservoir and `reservoir_invest_max` > 0, the master may enlarge it (`reservoir_investment`, at `reservoir_invest_cost` per MWh, cumulative cap `cumul_res_*`). An expansion that takes years to build (`reservoir_lead_time`) enters service that many years after it is decided ([Construction time](capacity-expansion.md#51a-construction-time)). Everything that scales with the reservoir size uses the in-service capacity, the existing one plus what was built up to that year: the level band of each representative day, the TSAM inter-day levels and the minimum level of the head fraction (HYD-6, whose span keeps the existing capacity). Earlier versions kept the existing capacity for the initial level, the TSAM boundaries and the head fraction, so water could not be carried across TSAM periods in the capacity built and the day started at a lower level than the dispatch. The capacity built reaches the dispatch as existing reservoir capacity from its build year on, in perfect-foresight and myopic runs; a myopic year's master also counts what earlier years built and has that much less left to build. Benders subproblems include it too, as a copy of the capacity the master built.

**Seasonal storage.** When `tsam_inter_period_linking` is enabled (TSAM time aggregation), the master carries the reservoir level through the year as for the batteries, by the superposition of Kotzur et al. [**[85]**](../reference/bibliography.md#ref85) ([capacity expansion §8.5.3](capacity-expansion.md#853-seasonal-storage-inter-period-linking)): each period keeps its own level trajectory from a free start, and an inter-day level, one per day of the year and year-cyclic, moves by the change of the period that day maps to and keeps each day's levels within the minimum and maximum level of the in-service capacity. A reservoir can thus be filled in a wet season and drawn down in a dry one, while each period's water counts in the year as often as its cost and energy (its weight): the weighted release equals the weighted inflow less spill and evaporation. The evaporation decays the inter-day level by \((1-\epsilon)^{H}\) per day. With head dependence (HYD-6) each period's start level is held at or below the inter-day level of each of its days, so the head the period sees is never more than the year gives. Earlier versions chained the periods once each in chronological order while their water counted × weight, which let the master release more water over the year than flowed in.

---


## 5. Configuration

See [GeneratorConfig — reservoir fields](../reference/config-reference.md#generatorconfig) for the YAML schema and the [generator element form](../gui/element-forms.md#reservoir-mode-hydro-generators) for the Studio GUI fields. The seasonal-storage toggle lives in [Global Settings](../gui/global-settings.md).
