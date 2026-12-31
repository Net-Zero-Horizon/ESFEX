# Constraint Catalog

Constraint names as they appear in the JuMP model (and in an LP file written by the solver). `{g}` generator, `{bi}` battery, `{b}` bus, `{ni}` node, `{t}` time step, `{y}` year, `{d}` representative day, `{s}` system, `{l}`/`{ℓ}` line. Every row has a name; where a row's description starts with a formula, the formula is the row. On a representative day of the master, the rows and variables built by the dispatch's functions (the `power_system.jl` and `transmission_dc.jl` tables) end in the day's `_y{y}_d{d}`, as the master's own day rows do: `balance_b3_t5_y2_d4` is the power balance of bus 3 at step 5 of day 4 of year 2. The formulation pages explain each family: [Operational Dispatch](../formulation/operational-dispatch.md), [Capacity Expansion](../formulation/capacity-expansion.md), [DC Power Flow](../formulation/dc-power-flow.md), [AC OPF](../formulation/ac-power-flow.md).

Generator and battery variables exist only for (unit, bus) pairs with capacity or investment potential, so there are no zero-capacity constraints. `bat_spillage_{bi}_{b}_{t}` is a variable name, not a constraint.

**In the dispatch a limit on one variable is its bound.** Where a row would read `variable <= limit` or `variable >= limit` and the limit holds no variable (a rating, a demand, a level), a dispatch model has no row: the limit is the upper or lower bound of the variable, and an LP file shows it in its bounds section. This holds for `gen_max_*`, `gseg_cap_*`, `max_load_shed_*`, `rooftop_curt_limit_*`, `bat_charge_max_*`, `bat_discharge_max_*`, `bat_soc_min_*`, `bat_soc_max_*`, `bat_spill_max_*`, `bseg_cap_*`, `res_min_level_*`, `res_max_level_*`, `res_pump_limit_*`, `electrolyzer_max_*`, `ev_loss_max_*`, `ev_max_charge_*`, `ev_max_v2g_*`, `ev_soc_min_*`, `ev_soc_max_*`, `line_cap_pos_*`, `line_cap_neg_*`, `pp_ne_max_*`, `pp_transport_cap_*`, `hr_arrival_overflow_max_*` and `hr_storage_max_*`. The name is a row where the variable is fixed and where the limit contradicts the variable's other bound (the model is infeasible, and its conflict names the row). Several limits on one variable leave the tightest as its bound. The master's models (monolithic and Benders) keep all these limits as rows: they are built once, the solver's presolve turns the rows into bounds, and the binding report reads their duals.

## power_system.jl --- Operational Dispatch

### Generator Constraints

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `gen_max_g{g}_b{b}_t{t}` | GEN-1a | `gen_output <= (rated_eff + invest + delay_cap) * availability`: capacity × availability (renewable profile, 1 otherwise, × scheduled-outage factor), for every generator |
| `gen_online_max_g{g}_b{b}_t{t}` | GEN-1b | `gen_output <= M_gb * status`; unit commitment only, committed units (every unit but a variable renewable and hydro); `M_gb = max(1.1·max D, 1e4, 1.1·(rated + invest_max))` |
| `gen_min_stable_g{g}_b{b}_t{t}` | GEN-2 | `gen_output >= min_power * rated * status`: minimum stable generation (unit commitment) |
| `ramp_up_g{g}_b{b}_t{t}` | GEN-3a | `gen_output[t] - gen_output[t-1] <= cap * min(1, ramp_up * Δt)`: ramp-up limit (omitted when `ramp_up <= 0`). With commitment it covers the units that stay on; a unit starts at up to `max(min_power, ramp_up * Δt)` (GEN-3c) |
| `ramp_down_g{g}_b{b}_t{t}` | GEN-3b | `gen_output[t-1] - gen_output[t] <= cap * min(1, ramp_down * Δt)` + the capacity lost with the availability: ramp-down limit. With commitment, a unit stops from up to `max(min_power, ramp_down * Δt)` (GEN-3d) |
| `ramp_up_seam_g{g}_b{b}`, `ramp_down_seam_g{g}_b{b}` | GEN-3s | Ramp limits between the previous window's last kept output and step 1 |
| (no row) | GEN-3 | In the dispatch, a ramp that covers the whole rating in one step (`ramp * Δt >= 1`) limits nothing, the output being between 0 and the capacity: no ramp row is written. `ramp_down_seam_*` stays where the previous window's output is above the capacity |
| `startup_detect_g{g}_b{b}_t{t}` | GEN-4 | Startup detection: `startup >= status[t] - status[t-1]` |
| `min_up_g{g}_b{b}_t{t}_tau{τ}` | GEN-5a | Minimum up time (in steps: `ceil(hours / Δt)`) |
| `min_down_g{g}_b{b}_t{t}_tau{τ}` | GEN-5b | Minimum down time |
| `min_up_seam_g{g}_b{b}_t{t}`, `min_down_seam_g{g}_b{b}_t{t}` | GEN-5s | `status[t] >= 1`, `status[t] <= 0`: steps left of the minimum time of a unit that started, or stopped, in the windows before |
| `gen_online_max_g{g}_b{b}_t{t}`, `gen_min_stable_g{g}_b{b}_t{t}` | GEN-6a | `gen_output <= rated / N * status`, `gen_output >= min_power * rated / N * status`: plant of `num_units` N > 1 (unit commitment): `status` = units online (integer 0..N), replaces GEN-1b and GEN-2 |
| `units_available_g{g}_b{b}_t{t}` | GEN-6b | `status <= ceil(N * availability)`, steps where fewer than N units are available |
| `min_up_g{g}_b{b}_t{t}` | GEN-6c | Units started in the last min-up steps, those of the windows before included, `<= status[t]` (N > 1, replaces GEN-5a) |
| `min_down_g{g}_b{b}_t{t}` | GEN-6d | Units shut down in the last min-down steps, those of the windows before included, `<= N - status[t]` (N > 1, replaces GEN-5b) |
| `gen_online_cap_g{g}_b{b}_t{t}` (variable) | RES-3 | Capacity of the units online, `<= rated / N * status` (`gen_online_cap_max_g{g}_b{b}_t{t}`) and `<= rated * availability`; spinning reserve and N-1 headroom of a plant of N > 1 units |

### PWL Cost Curve Constraints (Generators)

Generators with a PWL cost curve (several segments, or a flat curve whose `flat_price` differs from the fuel cost) have their output decomposed into segment variables linked to the aggregate output.

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `gseg_sum_g{g}_b{b}_t{t}` | PWL-G1 | `gen_output[g,b,t] == sum(gseg_{g}_{b}[k,t] for k)`: segment output summation |
| `gseg_cap_g{g}_b{b}_k{k}_t{t}` | PWL-G2 | `gseg_{g}_{b}[k,t] <= fraction_k * total_capacity * availability`: segment upper bound |

The objective applies per-segment marginal costs: `cost += marginal_cost_k * gseg[k,t]`, replacing the flat `fuel_cost * gen_output` term.

### Reservoir Constraints

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `res_initial_g{g}_b{b}` | HYD-3 | Initial level (`initial_level * capacity`, the previous window's level, or a TSAM boundary); not in a master day without TSAM linking |
| `res_cyclic_g{g}_b{b}` | HYD-3 | Representative day of the master: it ends at the level it starts with, which the model chooses |
| `res_dynamics_g{g}_b{b}_t{t}` | HYD-1 | Water balance over a step of `dt` hours: `level[t+1] = level[t]*(1-evap)^dt + dt*(inflow + cascade_in - output/eta_t + pump*eta_p - spillage)` |
| `res_min_level_g{g}_b{b}_t{t}`, `res_max_level_g{g}_b{b}_t{t}` | HYD-2 | Level bounds |
| `res_pump_limit_g{g}_b{b}_t{t}` | HYD-2 | Pump-back power limit, where the bus has pump capacity |
| `res_end_lower_g{g}_b{b}`, `res_end_upper_g{g}_b{b}` | HYD-3 | End level within `soc_end_tolerance` of the start level (a year solved as one window, the mid-term run; not a rolling window) |
| `res_end_target_g{g}_b{b}` | HYD-7 | Rolling window: end level at or above the level of the year's mid-term schedule; shortfall `res_end_short_g{g}_b{b}` priced at 10 % of VOLL per time step |
| `res_end_seasonal_g{g}_b{b}` | HYD-3 | End level equals the period's start level after evaporation plus its intra-period change (TSAM seasonal linking, TSAM-SOC1) |
| `res_min_release_g{g}_b{b}_t{t}` | HYD-4 | Minimum environmental flow: `output/eta_t + spillage >= min_release` |
| `res_head_limit_g{g}_b{b}_t{t}` | HYD-6 | Head-dependent power limit |
| `reservoir_pump` subtracted from power balance | HYD-1, PB-1 | Pump as demand-side load |

The HYD- numbers are the sections of [Reservoir Hydropower](../formulation/reservoir-hydro.md#3-constraints); RES- is the reserve (below). A unit has a level variable only where it has a reservoir (`reservoir_capacity > 0`), a spillage variable only when `reservoir_spillage_allowed`, and a pump variable only where the bus has pump capacity. No row fixes them to 0 elsewhere.

### Battery Constraints

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `bat_charge_max_bi{bi}_b{b}_t{t}` | BAT-1a | `charge <= MaxChargePower * outage_factor * availability`: maximum charge rate (degraded rating + investment) |
| `bat_discharge_max_bi{bi}_b{b}_t{t}` | BAT-1b | `discharge <= MaxDischargePower * outage_factor * availability`: maximum discharge rate |
| `bat_soc_dyn_bi{bi}_b{b}_t{t}` | BAT-2 | `soc[t+1] = soc[t]*(1-self_discharge) + (eta_c*charge - discharge/eta_d - spillage)*Δt`: SOC dynamics |
| `bat_soc_min_bi{bi}_b{b}_t{t}` | BAT-4a | `soc >= soc_min * capacity`: minimum SOC; after steps where the battery cannot charge (outage, zero availability) the floor is what full charging can hold against self-discharge |
| `bat_soc_max_bi{bi}_b{b}_t{t}` | BAT-4b | `soc <= soc_max * capacity`: maximum SOC (firm) |
| `bat_soc_initial_{bi}_{b}` | BAT-3 | Initial SOC (config, or the previous window's energy in MWh). In the master, only for a period linked to the others (TSAM): its free start level |
| `bat_soc_end_lower_{bi}_{b}` | BAT-5a | End-of-horizon SOC lower bound (only with `cyclic_end_soc = true`, the Julia default; the Python runner turns it off), at most the SOC that charging at every step can reach |
| `bat_soc_end_upper_{bi}_{b}` | BAT-5b | End-of-horizon SOC upper bound (same) |
| `bat_soc_end_floor_{bi}_{b}` | BAT-5c | Soft floor at the year-start SOC on the year's last window; shortfall `bat_soc_end_short_{bi}_{b}` priced at 10 % of VOLL per time step |
| `bat_power_bi{bi}_b{b}_t{t}` | BAT-6 | `charge/P_ch + discharge/P_dis <= o`: charge and discharge share the converter (`add_shared_power_limit!`) |
| `bat_min_cycling_{bi}_{b}` | BAT-7 | Minimum cycling requirement over period, capped at what the battery can charge in the window (none when it cannot charge); shortfall `bat_min_cycling_short_{bi}_{b}` priced at 10 % of VOLL per MWh |
| `bat_spill_max_bi{bi}_b{b}_t{t}` | BAT-8 | `spillage <= MaxDischargePower`: spillage power limit (batteries with `spillage = true`) |
| `bat_charge_bi{bi}_b{b}_ramp_{up,down}_t{t}`, `bat_discharge_bi{bi}_b{b}_ramp_{up,down}_t{t}` | BAT-9 | `±(charge[t] - charge[t-1]) <= ramp × Δt × MaxChargePower`, likewise discharge: ramp limits (`ramp_up` rising, `ramp_down` falling; none when 0 or ramp × Δt ≥ 1); at t = 1 from the previous window, `bat_charge_bi{bi}_b{b}_ramp_{up,down}_seam`, `bat_discharge_bi{bi}_b{b}_ramp_{up,down}_seam` |
| `bat_soc_link_{bi}_{b}` | BAT-M1 | Master/TSAM: end SOC equals the period's start level plus its intra-period change (TSAM-SOC1) |
| `bat_soc_cyclic_{bi}_{b}` | BAT-M2 | Master: each representative day ends at the SOC it starts with, a level the model chooses |

### PWL Cost Curve Constraints (Batteries)

Batteries with a discharge cost curve (also a single segment whose price differs from `throughput_degradation_cost`) have discharge power decomposed into segment variables analogously to generators.

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `bseg_sum_bi{bi}_b{b}_t{t}` | PWL-B1 | `bat_discharge[bi,b,t] == sum(bseg_{bi}_{b}[k,t] for k)`: segment discharge summation |
| `bseg_cap_bi{bi}_b{b}_k{k}_t{t}` | PWL-B2 | `bseg_{bi}_{b}[k,t] <= fraction_k * MaxDischargePower`: segment upper bound |

The objective applies per-segment marginal costs: `cost += marginal_cost_k * bseg[k,t]`, replacing the flat throughput degradation cost term.

### Reserve Constraints

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `reserve_static_{ni}_{t}` | RES-1 | Static reserve: `reserve_static + loss_of_reserve >= requirement` (per node and step with a requirement) |
| `reserve_static_held_{ni}_{t}` | RES-1 | Static reserve held at node `ni` = the system's held share (`reserve_static_share_s{k}_t{t}`, 0–1) × its requirement |
| `reserve_dynamic_avail_s{k}_t{t}` | RES-2a | Dynamic reserve of system `k` at most `dynamic_reserve_contribution` × rated power of its reservable units (committed units in UC) and batteries; in the master also of the reservable capacity built |
| `reserve_dynamic_req_{ni}_{t}` | RES-2b | Dynamic reserve requirement (per node with a requirement) |
| `reserve_dynamic_held_{ni}_{t}` | RES-2b | Dynamic reserve held at node `ni` = the system's held share (`reserve_dynamic_share_s{k}_t{t}`) × its requirement |
| `reserve_headroom_s{k}_t{t}` | RES-3 | Static + dynamic reserve of system `k` fit in the free capacity of its reservable generators and batteries (committed units in UC); in the master also of the reservable technologies and battery technologies built (RES-M1). Only for the systems and steps that require a reserve. In an economic dispatch a battery enters by its free power until a solution lacks the energy, and then by `bat_reserve` + `bat_reserve_cut` ([on demand](../formulation/operational-dispatch.md#stored-energy-behind-the-reserve-on-demand)) |
| `bat_reserve_power_bi{bi}_b{b}_t{t}`, `bat_reserve_cut_bi{bi}_b{b}_t{t}` | RES-0a | Discharge a battery can add as reserve + its discharge <= its discharge power; charge it can cut <= its charge. In the master also per battery technology and site built (`bt_reserve_power_*`, `bt_reserve_cut_*`) |
| `bat_reserve_energy_bi{bi}_b{b}_t{t}` | RES-0b | The energy the reserve takes for the node's `reserve_duration` <= the energy stored above the floor (`bt_reserve_energy_*` in the master) |

A node without a dynamic requirement has no dynamic reserve variable and no row of it.

### Power Balance

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `balance_b{b}_t{t}` | PB-1 | Power balance of a single-bus model: `gen + discharge + v2g + load_shed + rooftop = demand + electrolyzer + charge + pump + ev_charge + rooftop_curt`; reserves and flexible curtailment are not in it |
| `max_load_shed_b{b}_t{t}` | PB-1b | `load_shed <= max(bus demand, 0)` (0 on connection buses) |
| `rooftop_curt_limit_n{ni}_t{t}` | PB-1c | Rooftop curtailment at most the node's rooftop generation |
| `kcl_b{b}_t{t}` | DC-1 | Network power balance of a multi-bus model (DC power flow, below) |

### N-1 Security

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `n1_gen_reserve_system_t{t}` | N1-1 | Headroom of the other reservable units and batteries + `n1_gen_reserve_system_shortfall_t{t}` >= output of the largest unit. In a merged multi-system run one per system `k` (`n1_gen_reserve_system_s{k}_t{t}`), over that system's units, batteries and largest unit (likewise `scopf_n1_gen_reserve_s{k}_t{t}`, `n1_corrective_gen_s{k}_t{t}`) |
| `n1_trans_reserve_l{l}_t{t}_pos`, `_neg` | N1-2 | Per physical line: `±flow <= reserve_factor * capacity + n1_trans_over_l{l}_t{t}` |
| `scopf_line{l}_outage{k}_t{t}_pos`, `_neg` | N1-3 | SCOPF, for lines and transformers (numbered as their flows `pf_{l}_*`): `|f_l + LODF[l,k]·f_k| <= cap_l + scopf_over_l{l}_t{t}`. Added by the solve, only where the solution passes the limit |
| `scopf_n1_gen_reserve_t{t}` | N1-1 | SCOPF: same headroom test as `n1_gen_reserve_system_t{t}`, slack `scopf_n1_gen_reserve_shortfall_t{t}` |
| `n1_corrective_gen_t{t}` | N1-4 | SCOPF + corrective: ramp-limited headroom of all non-renewable units (`n1_corrective_gen_response_*`, each at most the unit's headroom, `n1_corrective_gen_response_max_g{g}_b{b}_t{t}`) + battery headroom + shortfall >= output of the largest unit |

The N-1 slacks are priced at `loss_of_reserve_static` × Δt; they are added to the objective after the constraints are built (`n1_security_shortfall_cost`). With `compute_security_cost`, a copy of the solved window is re-solved with these slacks free (`compute_n1_security_cost!`) to report the cost of N-1 security.

### Curtailment

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `curtailment_def_n{ni}_t{t}` | CUR-1 | `curtailment[ni,t] == available_RE - used_RE`: node curtailment of variable renewables (reservoir hydro excluded) |
| `curtailment[ni,t] <= available_RE` | CUR-2 | Upper bound |

The `max_curtailment_ratio` cap is not in the dispatch; see `max_curtailment_s*_y*` in the master.

### Renewable Energy Target

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `re_penetration_target` | RE-1 | `Δt·sum(renewable_gen) + re_target_shortfall >= target * Δt·sum(gen)` over the window, every generator; battery discharge not counted. With several systems, one row each (`re_penetration_target[{system}]`), whose right side adds to `sum(gen)` the system's net imports from the others. `re_target_shortfall` is one variable (MWh over the window), priced at `penalties.fre_penetration_loss`. Built only with a positive target (in a `development` run, the year's value on the master's RE path). The year's mid-term run has one row over the steps of each rolling window: `re_penetration_target_p{p}` with `re_target_shortfall_p{p}` from the second window on |
| `re_penetration_target[{system}]` | RE-1 | Multi-system run: the same, one per system over the generators at that system's nodes, with its own target and its own shortfall `re_target_shortfall[{system}]` |
| `re_growth_cap_s{k}` | RE-2 | Only in a `development` run and with `max_annual_increment` below 1: `Δt·sum(renewable_gen of the committed steps, system k) - re_growth_cap_over_s{k}_t1 <= allowance`. The year's renewable energy is (the renewable share of demand the dispatch of the year before reached + `max_annual_increment`) × the year's demand; the allowance is what is left of it less the renewable energy the year's mid-term schedule uses after the committed steps. The slack (renewable output that cannot be curtailed) is priced at the higher of `penalties.loss_of_load` and the RE shortfall price |
| `re_growth_cap_ahead_s{k}` | RE-2 | Window with look-ahead: `Δt·sum(renewable_gen of all the window's steps, system k) - re_growth_cap_over_s{k}_t1 - re_growth_cap_over_s{k}_t{K+1} <= what is left of the year's energy less what the mid-term schedule uses after the window's last step` |

### CO2 Emissions

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `CO2_budget_constraint` | CO2-2 | `Δt·sum(emission_factor / eff_at_rated * gen_output) <= annual_budget * window_hours / hours_per_year + violation` (t) |
| `CO2_budget_constraint[{system}]` | CO2-2 | Multi-system run: the same, one per system over that system's nodes, with its own budget and violation penalty |

The emissions per node and step (CO2-1) are an expression of the generation, not a variable with a defining row.

### Inertia

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `inertia_{t}` | INE-1 | `sum(gen_output * H) + sum((charge + discharge) * H_bat) + loss_of_inertia >= threshold` (MW·s) |

### EV Constraints

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `ev_soc_initial_n{ni}` | EV-7 | Initial fleet SOC |
| `ev_soc_dynamics_n{ni}_{t}` | EV-1 | `soc[t+1] = soc[t] + (eta_c*charge - v2g/eta_d - (driving - ev_loss))*Δt` |
| `ev_loss_max_n{ni}_{t}` | EV-2 | Unserved driving energy at most the driving energy |
| `ev_max_charge_n{ni}_{t}` | EV-3 | `charge <= max(P_ch*N/1000, 2*driving)` |
| `ev_max_v2g_n{ni}_{t}` | EV-4 | `v2g <= P_v2g*N/1000*availability` |
| `ev_soc_min_n{ni}_{t}`, `ev_soc_max_n{ni}_{t}` | EV-5 | SOC bounds |
| `ev_power_n{ni}_{t}` | EV-6 | Charging and V2G share the fleet's chargers |
| `ev_soc_cyclic_n{ni}` | EV-7 | End-of-window SOC equals initial SOC |
| `ev_zero_charge_n{ni}_{t}`, `ev_zero_v2g_n{ni}_{t}`, `ev_zero_soc_n{ni}_{t}`, `ev_zero_loss_n{ni}_{t}` | EV-0 | EV variables fixed to 0 at nodes without vehicles |

### Electrolyzer

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `electrolyzer_max_b{b}_t{t}` | ELZ-1 | Power at most the rated power × scheduled-outage availability (0 where none is configured); `electrolyzer_max_e{e}_b{b}_t{t}` for the second and later electrolyzers |
| `electrolyzer_ramp_up_b{b}_t{t}`, `electrolyzer_ramp_down_b{b}_t{t}` | ELZ-2 | `±(P[t] - P[t-1]) <= rated * min(1, ramp * Δt)`; omitted when the ramp is 0 |

### Demand & Sectoral

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `sectoral_lol_cap_{sector}_{ni}_{t}` | SEC-1 | Sectoral LOL <= the sector's demand at the node |
| `sectoral_lol_sum_{ni}_{t}`, `sectoral_lol_residual_{ni}_{t}` | SEC-2 | Load shed on the node's buses minus the sectoral LOL is in [0, node demand not covered by any sector]; that remainder is priced at VOLL × the demand-weighted mean of the node's sector criticalities (1 without sector demand) |
| `demand_shift_out_cap_{sector}_{ni}_{t}` | SHIFT-1 | Demand shifted out of a step at most `flexibility_ratio` × sector demand (flexible sectors with `delay_tolerance > 0`); the net shift enters the power balance |

### Cost Limits

The dispatch builds nothing, so it has no investment limits (the master's are under [Investment Limits](#investment-limits)).

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `operating_budget` | COST-1 | Only with a budget for the year's operation, `max_annual_operating_cost` or, with `budget_scope: total`, what the plan's investment leaves of `max_annual_investment`: `operating spending of the committed steps - operating_budget_excess_t1 <= window budget` (spending: fuel and maintenance per MWh, the committed steps' share of the fixed O&M, primary-energy fuel bought and transported; window budget: what is left of the year's less what the year's mid-term run spends after the committed steps; with the fuel supply chain on or without that run, what is left × the window's share of the remaining demand). In the mid-term run, one row over all its steps with the year's budget; the excess priced at `OPERATING_BUDGET_PENALTY` (1000 $/$), or at `penalties.investment_budget_violation` for the budget the plan leaves |

### User-Defined Constraints

Constraints from `custom_constraints` and plugins (`user_constraints.jl`) carry the name given in their specification (default `user_constraint`). They are added after all base constraints in the dispatch, the master and the stochastic master. See [Custom Constraints](../user-guide/custom-constraints.md).

---

## transmission_dc.jl --- DC Power Flow

### Network Balance (KCL)

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `kcl_b{b}_t{t}` | DC-1 | `net_inj == flow_sum`: Kirchhoff's Current Law at each bus (same terms as PB-1, plus converter injections and master extras) |
| `max_load_shed_dc_b{b}_t{t}` | DC-1b | `load_shed <= max(bus demand, 0)` |
| `rooftop_curt_limit_dc_n{ni}_t{t}` | DC-1c | Rooftop curtailment limit |

### Transmission Losses

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `loss_secant_pos_l{ℓ}_t{t}_k{k}`, `loss_secant_neg_l{ℓ}_t{t}_k{k}` | LOSS-1 | `ploss >= r (f_{k-1} + f_k) (±pf) - r f_{k-1} f_k`, `r = min(R_pu, 50) / S_base`: the loss of a line is above every secant of `r pf²`, one row per direction. `ploss_l{ℓ}_t{t}` is at most the loss at full flow |
| `kcl_b{b}_t{t}` | DC-1, LOSS-KCL | Each end supplies half the loss. With `quadratic` losses, their tangent is in the coefficients of the flows and the right-hand side of these rows |

The rows LOSS-1 exist with `loss_model: pwl` (secants placed by `pwl_loss_tolerance_mw`, LOSS-BP, a different number per line, at most 20) and `linear` (one of slope `clamp(R_pu, 0, 1)`), in the dispatch, the master and Benders. With `quadratic`, the default, and `none` there are no loss variables or rows. See [Transmission Losses](../formulation/dc-power-flow.md#transmission-losses).

### Kirchhoff's Voltage Law

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `kvl_{c}_{t}` | DC-2 | `sum(± 1e5 * x / S_base * pf) = 0` around cycle `c` of the existing lines in service at step `t` (a candidate corridor of 0 MW is in none), x ≤ 0 replaced by 0.01 |
| `flow_zero_{ℓ}_{t}` | DC-2z | `pf = 0` on lines below 0.1 MW that cannot be expanded |

There is no DC angle-difference limit; `max_angle_diff_deg` applies to AC-OPF only.

### Line Capacity

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `line_cap_pos_l{ℓ}_t{t}` | DC-5a | `flow <= (capacity + investment) * outage_factor`: line/transformer capacity (positive direction) |
| `line_cap_neg_l{ℓ}_t{t}` | DC-5b | `flow >= -(capacity + investment) * outage_factor`: line/transformer capacity (negative direction) |
| (no row) | DC-5 | In the monolithic master, an existing AC branch in service has these two rows for all its steps when a plan of two days loads it most, or once a solve finds its flow over the limit at some step ([Line limits of the master, on demand](../formulation/dc-power-flow.md#line-limits-of-the-master-on-demand)); candidate corridors, DC lines and branches out of service have them from the start |
| `interface_max_i{k}_t{t}` | DC-3b | `sum(direction * flow) <= limit_mw + investment on its lines`: the k-th entry of `transmission_interfaces`, a limit on a group of lines and transformers; on a master day `…_y{y}_d{d}` |
| `interface_min_i{k}_t{t}` | DC-3b | `sum(direction * flow) >= -(reverse_limit_mw + investment on its lines)` |
| `line_flow_abs_l{l}_t{t}_pos`, `_neg` | OBJ-17 | Lines with a `cost_per_mw_km` (inter-system links): `line_flow_abs_l{l}_t{t} >= ±flow`, charged length × `cost_per_mw_km` per MWh; on a master day `line_flow_abs_l{l}_t{t}_y{y}_d{d}` and its rows `…_pos`, `…_neg` |

### Devices

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `acdc_cap_c{c}_t{t}` | DC-6a | `rectify + invert <= rated_power * outage_factor`: AC/DC converter power limit |
| `freq_cap_c{c}_t{t}` | DC-6b | `freq_ab + freq_ba <= rated_power * outage_factor`: frequency converter power limit |
| `acdc_one_way_c{c}_t{t}`, `freq_one_way_c{c}_t{t}`; `{on}_max_c{c}_t{t}`, `{on}_min_c{c}_t{t}` | DC-6c | `on_f + on_b <= 1`, `min_power_mva * on <= flow <= rated_power * outage_factor * on`; unit commitment dispatch only, converters with `min_power_mva > 0`: binaries `{on}` = `acdc_on_rectify_c{c}`/`acdc_on_invert_c{c}`, `freq_on_a_to_b_c{c}`/`freq_on_b_to_a_c{c}` per step |

---

## master_problem.jl --- Capacity Expansion

### Investment Limits

Investment variables are per technology and battery technology and per site, the node that may build it (`tech_inv_y*_t*[n]`, `bat_tech_pow_inv_*[n]`, `bat_tech_cap_inv_*[n]`), created at investment-period start years. In the names of the candidates' rows and variables `n{n}` is the site's node; on a master network with several buses per node each bus takes a fixed share of the site's build and output ([candidate sites](../formulation/capacity-expansion.md#candidate-sites)).

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `cumul_tech_t{t}_n{n}` | TECH-1 | `sum_y(tech_invest) <= invest_max` of the node |
| `cumul_bat_tech_pow_bt{bt}_n{n}`, `cumul_bat_tech_cap_bt{bt}_n{n}` | TECH-2 | Battery-technology power and energy limits of the node |
| `bat_tech_min_dur_bt{bt}_n{n}_y{y}`, `bat_tech_max_dur_bt{bt}_n{n}_y{y}` | TECH-3 | Battery-technology E/P ratio per period |
| `cumul_res_g{g}_b{b}` | TECH-5 | Cumulative reservoir investment limit |
| `def_cap_tech_y{y}_t{t}_n{n}`, `def_cap_bt_pow_y{y}_bt{bt}_n{n}`, `def_cap_bt_en_y{y}_bt{bt}_n{n}`, `def_cap_trans_y{y}_{i}_{j}`, `def_cap_res_y{y}_g{g}_b{b}`, `def_cap_conv_y{y}_{kind}{c}`, `def_cap_fuel_y{y}_{kind}_{name}_{i}` | CUM-5 | Capacity state variable `cap_*` of year `y` = the capacity built and in service (CUM-1b, CUM-3, CUM-4, reservoirs, converters, fuel builds; technology and battery-technology builds degraded by age); the representative-day rows use `cap_*` |

### Budget

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `budget_y{y}` | BUD-1, BUD-2 | Technology, battery-technology, transmission (once per corridor, at `max(c_i, c_j)`) and reservoir investment (+ `budget_op_y{y}` with `budget_scope: total`) <= budget + `slack_budget_y{y}`, per period start, in M$; not built with `max_annual_investment: null` |
| `budget_y1_before{k}` | LT-4 | Myopic year: what its builds with a construction time are paid in the year `k` years before it <= what that year left of the budget + `slack_budget_y1_before{k}`, in M$; only for years in which something is paid |
| `budget_op_y{y}` | BUD-2a | Only with a budget and `budget_scope: total`: the variable `budget_op_y{y}` (M$) = the year's operating money (`budget_operating_cost`) / 10⁶ |

### Capacity Adequacy

Only with the system's `planning_reserve: true` (off by default).

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `cap_adequacy_y{y}_node{ni}` | CAP-1 | Firm capacity (firm share: capacity credit for variable renewables, peak-period mean availability for other units; batteries at most min(power, usable energy / storage firm hours), CAP-5) + net peak imports + slack >= peak demand × reserve margin |
| `bat_tech_firm_power_y{y}_bt{k}_n{n}` | CAP-5b | Firm power `bat_tech_firm_y{y}_bt{k}_n{n}` of battery technology `k` <= its power built and in service |
| `bat_tech_firm_energy_y{y}_bt{k}_n{n}` | CAP-5b | Storage firm hours × firm power <= its usable energy built and in service |
| `cap_import_max_y{y}_{m}_{n}` | CAP-3 | Peak import `cap_import_y{y}_{m}_{n}` <= transfer capacity between the nodes: lines and transformers between their buses plus what is built |

### RE Targets

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `re_target_s{s}_y{y}` | RE-1, RE-2, RE-3a | Annual renewable generation of system `s` (representative days scaled to the year) + `slack_re_s{s}_y{y}` (MWh, at `fre_penetration_loss` per MWh) >= max(the year's target, initial + y × `min_re_increment` up to the system's highest target) × its total generation and net imports from other systems; one per scenario (`_sc{k}`) in a stochastic master. Not built in a year where that share is 0 (a year without a target and `min_annual_increment: 0`) |
| `re_max_increment_s{s}_y{y}` | RE-3b | Renewable generation <= what the previous year's renewable share of demand allows + `max_re_increment` × demand + `slack_re_cap_s{s}_y{y}` (at VOLL), in GWh; year 1 from the initial share × demand (myopic: the share of demand last year achieved), later years last year's `re_cap_energy` × the demand growth; one per scenario (`_sc{k}`) in a stochastic master |
| `re_cap_energy_s{s}_y{y}` | RE-3d | Only with `max_re_increment` < 1: the variable `re_cap_energy_s{s}_y{y}` (GWh) = the year's renewable generation (representative days scaled to the year) / 10³; one per scenario (`_sc{k}`) in a stochastic master |

### Retirement and Life Extension

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| Age-based: `age_at_year >= lifetime -> capacity = life_extension` | RET-1 | Existing units within their lifetime count their rating degraded by age (generators and batteries, power and energy, CUM-1/CUM-2); past it they keep only `gen_life_ext_*` / `bat_life_ext_*`, each at most that degraded rating, and nothing where the unit may not be extended (`life_extension` off: no variable, and no day variables or rows of the unit from that year on); investments retire after `lifetime` |
| `cascade_gen_g{g}_n{n}_y{y}`, `cascade_bat_b{bi}_n{n}_y{y}` | RET-2 | Life extension can only decrease over time |

### Operational Validation (Representative Days)

The days reuse the dispatch constraints above (generators and batteries with capacity overrides: their capacity in service that year, degraded by age as the dispatch degrades it, or life-extended; a battery's charge power is that discharge power × its `MaxChargePower` / `MaxDischargePower`; reservoirs, reserves, inertia, power balance, curtailment), with names prefixed per day, plus:

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `tech_cap_t{t}_n{n}_ts{ts}_y{y}_d{d}` | OP-1 | Technology output <= cumulative capacity `cap_tech_y{y}_t{t}_n{n}` (× availability for renewables) |
| `tech_seg_cap_t{t}_n{n}_k{k}_ts{ts}_y{y}_d{d}` | OP-1b | Technology with a `fuel_cost_curve`: segment `k` <= `fraction_k` × cumulative capacity (× availability); the segments sum to the output (`tech_seg_sum_t{t}_n{n}_ts{ts}_y{y}_d{d}`) and are charged their marginal costs instead of `fuel_cost` |
| `bt_pow_cap_*`, `bt_soc_cap_*`, `bt_soc_min_*` | OP-2a | Battery-technology power (charge + discharge <= power built × availability, one converter) and energy limits, the minimum state of charge included; BAT-9 ramp limits on the power built (`bt_charge_bt{bt}_n{n}_ramp_{up,down}_t{t}_y{y}_d{d}`, likewise `bt_discharge_*`) |
| `bt_soc_dyn_*`, `bt_soc_cyc_*`, `bt_soc_link_*` | OP-2b | Battery-technology SOC: dynamics (`× Δt`), cyclic; in a linked TSAM period the end is the start plus the period's change (`bt_soc_delta_*`) |
| `bt_soc_zero_*`, `bt_dis_zero_*`, `bt_ch_zero_*` | OP-2c | Battery technology fixed to 0 where its efficiency is 0 |
| `lol_sec_ub_{sector}_y{y}_d{d}_n{n}_t{t}` | OP-5 | Sectoral LOL <= sector demand at the bus |
| `lol_sec_sum_y{y}_d{d}_n{n}_t{t}`, `lol_sec_residual_y{y}_d{d}_n{n}_t{t}` | OP-5 | Bus load shed minus sectoral LOL is in [0, bus demand not covered by any sector] (the sectoral LOL is part of the load shed) |
| `uc_online_max_*`, `uc_out_max_*`, `uc_out_min_*`, `uc_startup_def_*` (`…_g{g}_b{b}_t{t}_y{y}_d{d}`) | SU-1 | With `use_uc_in_dispatch`: online capacity `uc_online_g{g}_b{b}_y{y}_d{d}[t]` at most the unit's capacity that year, output between `min_power` × it and it, start-ups `uc_startup_g{g}_b{b}_y{y}_d{d}[t]` at least its rise (cyclic over the day) ([capacity expansion §8.3.10](../formulation/capacity-expansion.md#8310-start-ups-lp)) |
| `max_curtailment_s{σ}_y{y}` | CURT-1 | Annual, per system: curtailment (existing + technologies) over the year <= `max_curtailment_ratio` × RE generation over the year (+ the RE-3c exemption) + the excess `curtailment_excess_s{σ}_y{y}` (MWh/yr, at max(10⁴, 100 × the dearer of the RE shortfall price and the curtailment cost) $/MWh); a stochastic scenario's `max_curtailment_sc{k}_s{σ}_y{y}` |

### TSAM Inter-Period Linking

Seasonal storage by the superposition of inter- and intra-period states (Kotzur et al. 2018), [capacity expansion §8.5.3](../formulation/capacity-expansion.md#853-seasonal-storage-inter-period-linking).

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `soc_intra_hi_y{y}_b{b}_n{n}_p{p}_t{t}`, `soc_intra_lo_y{y}_b{b}_n{n}_p{p}_t{t}` (on the variables `soc_intra_max_y{y}_b{b}_n{n}_p{p}`, `soc_intra_min_y{y}_b{b}_n{n}_p{p}`) | TSAM-SOC2 | The period's highest and lowest SOC relative to its start (`soc_start_*`; its change `soc_delta_*`) |
| `soc_inter_y{y}_b{b}_n{n}_chain_d{d}` | TSAM-CHAIN | Inter-day SOC: start of day d+1 = start of day d + the change of day d's period (year-cyclic, d = 0…364) |
| `soc_inter_y{y}_b{b}_n{n}_max_d{d}`, `soc_inter_y{y}_b{b}_n{n}_min_d{d}` | TSAM-CAP | Day d's SOC within [0, the battery's energy in service that year] (life-extended energy included, as the period's SOC bound) |
| `bt_soc_intra_hi_*`, `bt_soc_intra_lo_*`, `bt_soc_inter_*_chain_d{d}`, `bt_soc_inter_*_max_d{d}`, `bt_soc_inter_*_min_d{d}` (`…_y{y}_bt{bt}_n{n}…`, `n` the first node of the site) | TSAM-SOC2, TSAM-CHAIN, TSAM-CAP | The same rows for the battery technologies, within `soc_min` and `soc_max` × the energy built and in service that year |
| `reslvl_intra_hi_y{y}_g{g}_n{n}_p{p}_t{t}`, `reslvl_intra_lo_y{y}_g{g}_n{n}_p{p}_t{t}` (on the variables `reslvl_intra_max_y{y}_g{g}_n{n}_p{p}`, `reslvl_intra_min_y{y}_g{g}_n{n}_p{p}`) | TSAM-SOC2 | The period's highest and lowest reservoir level relative to its (evaporating) start (`reslvl_start_*`; its change `reslvl_delta_*`) |
| `reslvl_inter_y{y}_g{g}_n{n}_chain_d{d}` | TSAM-CHAIN | Inter-day reservoir level, decayed by the period's evaporation, plus the change of day d's period (year-cyclic) |
| `reslvl_inter_y{y}_g{g}_n{n}_max_d{d}`, `reslvl_inter_y{y}_g{g}_n{n}_min_d{d}` | TSAM-CAP | Day d's levels within [min level, max level] × the in-service reservoir capacity |
| `reslvl_inter_y{y}_g{g}_n{n}_head_d{d}` | TSAM-HEAD | With head dependence: the period's start level ≤ the inter-day level of each of its days |

In the stochastic master these names carry a scenario tag.

### Families in the binding report

After each master solve the rows are grouped into these families for the binding-constraint report (`master_diagnostics.jl`, written to [`/diagnostics/master`](hdf5-output-schema.md#diagnosticsmaster); see [Why did the master build this?](../user-guide/master-problem.md#why-did-the-master-build-this-binding-constraints-and-duals)). A row belongs to the family with the longest matching name prefix; a build limit counts both as a row over the horizon and as the upper bound of the year's investment variable (a one-year master holds it twice, and either may carry the dual). The kind decides how the report shows it: `policy` and `build_limit` families are named in the log digest, `operation` families are summarised by the number of rows they bind, `structural` ones (definitions and dynamics, always tight) are counted but left out of the top rows. Other rows fall back to a family named after the row without its index tokens (`s1`, `y2`, `ts5`…), kind `other`; a user-defined constraint is its own family `user:<name>`; every row has a name, and a row without one would be family `unnamed`.

| Family | Label | Rows | Catalogue | Kind | Dual unit |
|--------|-------|------|-----------|------|-----------|
| `re_target` | RE target | `re_target*` | RE-2 | policy | $/MWh |
| `re_growth_cap` | RE growth cap (max_re_increment) | `re_max_increment*` | RE-3b | policy | $/MWh |
| `curtailment_cap` | Curtailment cap | `max_curtailment*` | CURT-1 | policy | $/MWh |
| `budget` | Annual budget | `budget_y*` | BUD-1 | policy | $/$ |
| `adequacy` | Capacity adequacy (reserve margin) | `cap_adequacy*` | CAP-1 | policy | $/MW |
| `adequacy_import` | Adequacy import limit | `cap_import_max*` | CAP-3 | policy | $/MW |
| `adequacy_storage_firm` | Storage firm capacity | `bat_tech_firm_power*`, `bat_tech_firm_energy*` | CAP-5b | policy | $/MW |
| `co2_budget` | CO2 budget | `co2_budget*` | CO2-1 | policy | $/t |
| `tech_build_limit` | Technology build limit | `cumul_tech*`; upper bound of `tech_inv*` | TECH-1 | build_limit | $/MW |
| `storage_power_build_limit` | Storage power build limit | `cumul_bat_tech_pow*`; upper bound of `bat_tech_pow_inv*` | TECH-2 | build_limit | $/MW |
| `storage_energy_build_limit` | Storage energy build limit | `cumul_bat_tech_cap*`; upper bound of `bat_tech_cap_inv*` | TECH-2 | build_limit | $/MWh |
| `storage_duration` | Storage duration (E/P) bounds | `bat_tech_min_dur*`, `bat_tech_max_dur*` | TECH-3 | build_limit | $/MWh |
| `reservoir_build_limit` | Reservoir build limit | `cumul_res*`; upper bound of `res_inv*` | TECH-5 | build_limit | $/MWh |
| `converter_build_limit` | Converter build limit | `cumul_conv*`; upper bound of `conv_inv*` |  | build_limit | $/MW |
| `electrolyzer_build_limit` | Electrolyzer build limit | `elz_inv_total*`; upper bound of `elz_inv*` |  | build_limit | $/MW |
| `fuel_storage_build_limit` | Fuel storage build limit | `fuel_storage_inv_total*`; upper bound of `fuel_storage_inv*` |  | build_limit | $/unit |
| `fuel_transport_build_limit` | Fuel transport build limit | `fuel_transport_inv_total*`; upper bound of `fuel_transport_inv*` |  | build_limit | $/unit |
| `retirement_cascade` | Retirement cascade | `cascade_gen*`, `cascade_bat*` | RET-2 | build_limit | $/MW |
| `tech_capacity` | Technology capacity (hourly) | `tech_cap*`, `tech_seg_cap*` | OP-1, OP-1b | operation | $/MW |
| `storage_power` | Storage power (hourly) | `bt_pow_cap*` | OP-2a | operation | $/MW |
| `storage_energy` | Storage energy (hourly) | `bt_soc_cap*`, `bt_soc_min*` | OP-2a | operation | $/MWh |
| `storage_reserve_power` | Storage power behind the reserve | `bat_reserve_power*`, `bat_reserve_cut*`, `bt_reserve_power*`, `bt_reserve_cut*` | RES-0a | operation | $/MW |
| `storage_reserve_energy` | Stored energy behind the reserve | `bat_reserve_energy*`, `bt_reserve_energy*` | RES-0b | operation | $/MWh |
| `load_shed_limit` | Load shed at most the demand | `max_load_shed*` | PB-1b | operation | $/MW |
| `reserve_headroom` | Reserve headroom | `reserve_headroom*` | RES-3 | operation | $/MW |
| `reserve_static` | Static reserve requirement | `reserve_static*` | RES-1 | operation | $/MW |
| `reserve_dynamic` | Dynamic reserve | `reserve_dynamic_req*`, `reserve_dynamic_avail*` | RES-2b, RES-2a | operation | $/MW |
| `inertia` | Inertia floor | `inertia*` | INE-1 | operation | $/MWs |
| `sector_load_shed_limit` | Sectoral load shed limit | `lol_sec_ub*` | OP-5 | operation | $/MW |
| `storage_inter_day` | Storage inter-day level | `soc_inter*`, `bt_soc_inter*` | TSAM-CAP | operation | $/MWh |
| `reservoir_inter_day` | Reservoir inter-day level | `reslvl_inter*` | TSAM-CAP | operation | $/MWh |
| `reservoir_level` | Reservoir level bounds | `res_max_level*`, `res_min_level*` | HYD-2 | operation | $/MWh |
| `reservoir_min_release` | Reservoir minimum release | `res_min_release*` | HYD-4 | operation | $/MW |
| `fuel_coupling` | Fuel for power | `pe_coupling*` | PE-8 | operation | $/MWh |
| `fuel_supply` | Fuel supply limit | `pp_max_supply*` | PE-1 | operation | $/unit |
| `fuel_transport` | Fuel transport capacity | `pp_transport_cap*` | PE-2 | operation | $/unit |
| `fuel_tank` | Fuel tank capacity | `hr_storage_max*` | PE-5 | operation | $/unit |
| `gen_capacity` | Generator capacity (hourly) | `gen_max*`, `gseg_cap*` | GEN-1a, PWL-G2 | operation | $/MW |
| `gen_ramp` | Generator ramp limit | `ramp_up*`, `ramp_down*` | GEN-3a, GEN-3b | operation | $/MW |
| `master_commitment` | Start-ups (LP relaxation) | `uc_*` | SU-1 | operation | $/MW |
| `battery_power` | Battery power (hourly) | `bat_charge_max*`, `bat_discharge_max*`, `bat_power*`, `bseg_cap*` | BAT-1a, BAT-1b, BAT-6, PWL-B2 | operation | $/MW |
| `battery_energy` | Battery energy (hourly) | `bat_soc_max*`, `bat_soc_min*` | BAT-4b, BAT-4a | operation | $/MWh |
| `storage_ramp` | Storage ramp limit | `bat_charge_bi*`, `bat_discharge_bi*`, `bt_charge_bt*`, `bt_discharge_bt*` | BAT-9 | operation | $/MW |
| `line_capacity` | Line capacity (hourly) | `line_cap_pos*`, `line_cap_neg*` | DC-5a, DC-5b | operation | $/MW |
| `transmission_interface` | Limit of a group of lines (hourly) | `interface_max*`, `interface_min*` | DC-3b | operation | $/MW |
| `converter_capacity` | Converter capacity (hourly) | `acdc_cap*`, `freq_cap*` | DC-6a, DC-6b | operation | $/MW |
| `electrolyzer_power` | Electrolyzer power (hourly) | `electrolyzer_max*`, `electrolyzer_ramp*` | ELZ-1, ELZ-2 | operation | $/MW |
| `capacity_state` | Capacity state definitions | `def_*` | CUM-5 | structural | $/MW |
| `budget_operating` | Budget: the year's operating money | `budget_op*` | BUD-2a | structural | $/$ |
| `re_growth_cap_energy` | RE growth cap: the year's renewable generation | `re_cap_energy*` | RE-3d | structural | $/MWh |
| `storage_soc` | Storage SOC (dynamics, cyclic) | `bt_soc_dyn*`, `bt_soc_cyc*`, `bt_soc_link*` | OP-2b | structural | $/MWh |
| `storage_zero` | Storage fixed to 0 | `bt_soc_zero*`, `bt_dis_zero*`, `bt_ch_zero*` | OP-2c | structural | $/unit |
| `battery_soc` | Battery SOC (dynamics, initial, links) | `bat_soc_dyn*`, other `bat_soc*` | BAT-2, BAT-M | structural | $/MWh |
| `sector_load_shed_split` | Sectoral load shed split | `lol_sec_sum*`, `lol_sec_residual*` | OP-5 | structural | $/MW |
| `reserve_share` | Reserve held per node | `reserve_static_held*`, `reserve_dynamic_held*` | RES-1, RES-2b | structural | $/MW |
| `kvl` | Kirchhoff's voltage law | `kvl*` | DC-2 | structural | $/unit |
| `flow_zero` | Branch flow fixed to 0 | `flow_zero*` | DC-2z | structural | $/MW |
| `reservoir_dynamics` | Reservoir water balance | `res_dynamics*`, `res_cyclic*` | HYD-1, HYD-3 | structural | $/MWh |
| `fuel_tank_balance` | Fuel tank balance | `hr_storage_balance*` | PE-4 | structural | $/unit |
| `power_balance` | Power balance | `balance*`, `kcl*` | PB-1, DC-1 | structural | $/MWh |
| `line_losses` | Line losses | `loss_secant*` | LOSS-1 | structural | $/MW |
| `line_flow_abs` | Line flow for its cost (absolute value) | `line_flow_abs*` | OBJ-17 | structural | $/MW |
| `curtailment_definition` | Curtailment definition | `curtailment_def*` | CUR-1 | structural | $/MWh |
| `cost_curve_segments` | Cost-curve segments | `gseg_sum*`, `bseg_sum*`, `tech_seg_sum*` | PWL-G1, PWL-B1, OP-1b | structural | $/MW |
| `intra_period_range` | Intra-period level range | `soc_intra_hi*`, `soc_intra_lo*`, `bt_soc_intra_hi*`, `bt_soc_intra_lo*`, `reslvl_intra_hi*`, `reslvl_intra_lo*` | TSAM-SOC2 | structural | $/MWh |
| `transmission_build_limit` | Transmission build limit | `cumul_trans*` (one per pair of nodes); upper bound of `trans_inv*` | TECH-6 | build_limit | $/MW |
| `life_extension_limit` | Life extension up to the rating | upper bound of `gen_life_ext*`, `bat_life_ext*` | RET-1 | build_limit | $/MW |

The slack families of the same report (`slacks` dataset): `budget` (`slack_budget_y{y}`, $), `adequacy` (`slack_cap_y{y}_node{n}`, MW), `re_target` (`slack_re_s{s}_y{y}`, MWh/yr), `re_growth_cap` (`slack_re_cap_s{s}_y{y}`, MWh/yr), `curtailment_cap` (`curtailment_excess_s{s}_y{y}`, MWh/yr), `co2_budget` (`co2_budget_violation_y{y}_{group}`, t), and on the representative days, scaled to the year: `load_shed` (`op_y{y}_d{d}_ll`), `load_shed_sector_<sector>` (`op_y{y}_d{d}_lol_<sector>`, part of the load shed), `reserve_static_shortfall` (`_rs_loss`), `reserve_dynamic_shortfall` (`_rd_loss`) and `inertia_shortfall` (`_inertia_loss`).


## benders.jl --- Benders Decomposition

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `benders_cut_y{y}_d{d}_iter{k}` | BEN-CUT | Master: optimality cut on `theta_y{y}_d{d}`, one per day subproblem and iteration, from the reduced costs of the subproblem's copies; a cut of more than 10⁶ $ is written in a larger unit |
| `day_share_re_target_s{s}_y{y}`, `day_share_re_cap_s{s}_y{y}`, `day_share_re_share_s{s}_y{y}`, `day_share_curtailment_s{s}_y{y}` | BEN-SHARE | Master, years of more than one day: the days' shares of an annual row of system `s` (variables `day_share_{row}_s{s}_y{y}_d{d}`, GWh/year, free) add up to zero |
| `day_share_co2_{group}_y{y}` | BEN-SHARE | Master, years of more than one day: the fractions of a CO2 budget the days may emit (variables `day_share_co2_{group}_y{y}_d{d}` ≥ 0) add up to one |
| `benders_level` | BEN-LEVEL | Master, only while a point inside the level set is solved: the master's objective ≤ lower bound + 0.5 × (upper − lower bound) |
| `co2_budget_y{y}_{group}` | CO2-1 | Day subproblem: the day's emissions, scaled to the year, within the day's fraction of the budget plus `co2_budget_violation_y{y}_{group}` |
| `re_target_s{s}_y{y}`, `re_max_increment_s{s}_y{y}` | RE-2, RE-3b | Day subproblem: the day's part of the RE target or floor (shortfall `slack_re_s{s}_y{y}`) and, with `max_re_increment` < 1, of the growth cap on demand, measured from a copy of the master's renewable share of demand of the year before; each with the day's share of the annual row |
| `re_share_s{s}_y{y}` | BEN-RE | Day subproblem (growth cap only): the day's renewable generation + `re_share_short_s{s}_y{y}` (at `re_cap_penalty`) + the day's share >= the master's `re_energy_ratio_s{s}_y{y}` (a copy) × the day's demand |
| `max_curtailment_s{s}_y{y}` | CURT-1 | Day subproblem: the day's part of each system's annual curtailment limit, with its excess `curtailment_excess_s{s}_y{y}` priced as in the monolithic master and the day's share of the annual row |
| `copy_{master variable} == value` | BEN-COPY | Day subproblem: a master variable the day reads (a capacity state of the year, a life extension, an RE share of demand, a day share), fixed to the plan's value; its reduced cost is the variable's coefficient in the cut |

The Benders master contains TECH, CUM-5, BUD, RET-2, CAP, the day shares and the cuts, and nothing else: no constraint of its own links investment to operation. Each day's subproblem is the monolithic master's block of that day (the rows of `master_problem.jl` above, named `_y{y}_d{d}` as there) with the day's part of the year's annual rows.

---

## primary_energy.jl --- Fuel Supply Chain

### Investment

The dispatch builds no fuel infrastructure. The master's build limits are `fuel_storage_inv_total_{f}_{n}`, `fuel_transport_inv_total_{f}_{r}` and `elz_inv_total_e{e}_b{b}` (`master_fuel.jl`, PE-5d).

### Periodic Supply, Transport and Demand

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `pp_max_supply_{f}_{n}_{p}` | PE-1 | Supply <= annual availability prorated to the period × disruption factor + excess slack |
| `pp_transport_cap_{f}_r{r}_{p}` | PE-2 | Transport capacity × the period's mean `fuel_route` outage availability |
| `pp_transport_steps_{f}_r{r}_{p}` | PE-3b | The period's steps' shipments `hr_transport_{f}_r{r}[t]` add up to its shipment `T[r, p]` |
| `pp_ne_max_{f}_{s}_{n}_{p}`, `pp_ne_satisfy_{f}_{s}_{n}_{p}` | PE-6 | Non-electric demand |

Each step's shipment `hr_transport_{f}_r{r}[t]` leaves its origin in that step and reaches the destination tank `τ` steps later, times `(1 − losses_fraction * distance_km / 100)` (PE-3, PE-3b); these arrivals and departures enter the tank balance below. In rolling-horizon dispatch, fuel shipped in a window's committed steps that arrives after them is a fixed arrival of the next window (`scheduled_arrivals`). There are no periodic storage levels. In a dispatch window and in each day of the master a fuel's rows exist only at the nodes that need them: its balance where the fuel reaches (a tank, a route end, a user, fuel in transit), its level limits where it is held, its coverage where a unit, a candidate technology's site or a non-electric demand burns it; the fuel's variables elsewhere are all 0.

### Tanks and Hourly Use

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `hr_storage_initial_{f}_{n}` | PE-H1 | Tank initial level |
| `hr_storage_cyclic_{f}_{n}` | PE-H1 | In the master's representative days: the tank ends each period at its starting level (no initial level) |
| `hr_storage_balance_{f}_{n}_{t}` | PE-4 | `V[t+1] = V[t] + eta * (local supply + arrivals - overflow [+ electrolyzer H2 for Hydrogen]) - drawn - departures` (no loss on V) |
| `hr_arrival_overflow_max_{f}_{n}_{t}` | PE-4b | `overflow <= scheduled arrival`, only at the nodes and steps where a shipment of an earlier window arrives |
| `hr_storage_dispatch_rate_*` | PE-H3 | Drawn <= rate × Δt × capacity (rate per hour; only at nodes with a tank) |
| `hr_storage_min_*`, `hr_storage_max_*`, `hr_storage_min_final_*` | PE-5 | Tank level bounds (after each step; minimum also at period ends, and not during a tank outage). The maximum is 0 at a node without a tank |
| `hr_storage_outage_lo_{f}_{n}_{t}`, `hr_storage_outage_hi_{f}_{n}_{t}` | PE-5d | `fuel_storage` outage: the locked share of the level at the outage start stays, only the available share of the capacity is used |
| `hr_storage_min_last_{f}_{n}` | PE-5 | Development mode: the window ends with the tank >= 10 % of capacity |
| `hr_storage_end_{f}_{n}_{t}`, `hr_storage_end_over_{f}_{n}` | PE-5f | Dispatch windows, every fuel but `Hydrogen`: `V[t+1] + short >= initial level` at the last committed step and at the last step, `V[H+1] - over <= initial level`; both priced in the objective, not reported |
| `hr_demand_coverage_{f}_{n}_{t}` | PE-5e | Drawn + shortfall = fuel for power + non-electric use (equality) |
| `hr_ne_limit_{f}_{s}_{n}_{t}` | PE-H6 | Hourly non-electric use limit |
| `link_supply_storage_in_*`, `link_ne_*` | PE-LINK | A period's local supply and non-electric use add up over its steps |
| `pe_coupling_gen{g}_n{n}_{t}` | PE-8 | `Σ_b∈n gen_output[g, b, t] * Δt = fuel_for_power[n, t] * mwhe_per_unit` (equality, per unit and node) |
| `pe_coupling_tech{k}_n{n}_{t}` | PE-8 | The same for candidate technology k in the master, at the nodes of its sites: `Σ_b∈n tech_output[k, b, t] * Δt = fuel_for_power[n, t] * mwhe_per_unit` |

The dispatch electrolyzers (ELZ-1/ELZ-2 in `power_system.jl`) have no constraint of their own here: their hydrogen is a term of the `Hydrogen` tank balance (PE-H2). `electrolyzer.jl` defines its own electrolyzer constraints, which the runner does not use.

---

## mga.jl --- MGA and SPORES

### Cost Slack Constraint

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `total_cost <= (1 + slack) * optimal_cost` | MGA-1 | Near-optimal cost slack: total system cost must be within `slack_fraction` of the cost-optimal objective. Shared by both methods |

### MGA — Classical Hop-Skip-Jump diversity objective

The HSJ objective (DeCarolis 2011) replaces the cost objective after the cost-optimal solution is found. Each investment variable is weighted by the number of earlier plans in which it was above `investment_threshold` MW. No auxiliary variables or constraints.

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `min sum(w_i * x_i)` | MGA-4 | Hop-Skip-Jump: \(\min \sum_i w_i x_i\) over every investment variable of every period (candidate technology site, battery technology site power, corridor; MW, not divided by limits), \(w_i\) = number of earlier plans (cost-optimal first) with \(x_i > \tau\) (MGA-2, MGA-3). Used by `run_mga_spores` and by a SPORES sweep when `:hsj_diversity` is in the objective list. Implemented by `set_capacity_scores_objective!` with `hsj_elements` and `hsj_weights` |

### SPORES — Per-objective sweep

Each SPORES objective replaces the cost objective under the same cost-slack envelope (MGA-1). All are linear and add no variables or constraints to the master.

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `min sum(I)` | SPORES-1 | Minimum total build: \(\min \sum_{y,t,n} I^{tech} + \sum_{y,b,n} I^{bat,P} + \sum_{y,(i,j)} I^{tr}\). No auxiliary variables. Implemented by `set_min_build_objective!` |
| `min sum(w_k * I_k)` | SPORES-2 | SPORES scores (`capacity_scores`): \(\min \sum_k w_k \sum_y I_{k,y}\) over every site of every candidate technology, every site of every battery technology (power) and every corridor. Scores \(w_k\) computed after each solve from the plans before it (SPORES-3 `evolving_average` or SPORES-4 `relative_deployment`). No auxiliary variables. Implemented by `set_capacity_scores_objective!` |

---

## transmission_acopf.jl --- AC Optimal Power Flow

### Voltage Constraints

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `soc_{l}_{t}` | AC-SOC | SOC relaxation as a rotated second-order cone: `w_i · w_j >= wr² + wi²` per branch (in SDP, of the cliques of two buses) |
| `psd_{c}_{t}` | AC-SDP | SDP relaxation: voltage matrix positive semidefinite over the buses of clique `c` (three or more) |
| `wi_reversed_{l}_{t}` | AC-SDP | `wi` of a branch in parallel with an earlier one drawn the other way: minus that one's |
| `qc_wr_lb_{l}_{t}`, `qc_wr_ub_{l}_{t}` | AC-QC1 | QC tighter bounds on wr using cos bounds |
| `qc_wi_lb_{l}_{t}`, `qc_wi_ub_{l}_{t}` | AC-QC2 | QC tighter bounds on wi using sin bounds |
| `qc_cos_env_{l}_{t}` | AC-QC3 | QC convex envelope for cos relaxation |
| `qc_angle_ub_{l}_{t}`, `qc_angle_lb_{l}_{t}` | AC-QC4 | QC angle bounds via tan(θ_max) |
| `angle_ub_{l}_{t}`, `angle_lb_{l}_{t}` | AC-ANG | Polar angle difference limits |
| `angle_ub_rect_{l}_{t}`, `angle_lb_rect_{l}_{t}` | AC-ANGR | Rectangular angle difference limits |
| `vm_lb_{i}_{t}`, `vm_ub_{i}_{t}` | AC-VM | Rectangular voltage magnitude bounds: `v_min² ≤ e² + f² ≤ v_max²` |

### Power Balance

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `kcl_p_{i}_{t}` | AC-P | Active power balance: `net_injection_MW = base_mva × Σ P_flow_pu` |
| `kcl_q_{i}_{t}` | AC-Q | Reactive power balance: `Q_gen - Q_load + Q_slack = base_mva × Σ Q_flow_pu` |
| `max_load_shed_acopf_b{b}_t{t}` | AC-LS | `load_shed <= max(bus demand, 0)` |
| `rooftop_curt_ub_n{ni}_{t}` | AC-RC | Rooftop curtailment limit |

### Line Limits

| Label Pattern | Family | Description |
|---------------|--------|-------------|
| `sline_from_{l}_{t}` | AC-SL1 | Apparent power from-side: second-order cone for SOC/QC/SDP, only where the solution passes the limit; quadratic `P² + Q² ≤ cap²` for Polar/Rect |
| `sline_to_{l}_{t}` | AC-SL2 | Apparent power to-side (same form) |

---

## Constraint Count Summary

| Module | Approximate Constraint Families | Main Variables |
|--------|----------------------|-----------|
| `power_system.jl` | ~45 families + PWL segments | gen_output, gen_status, bat_charge, bat_discharge, bat_soc, reservoir_level, reservoir_pump, reservoir_spillage, load_shed, curtailment, reserves, ev_charging, ev_v2g, ev_soc, electrolyzer_power, gen_seg_output, bat_seg_discharge |
| `master_problem.jl` | ~25 families | tech_investment, bat_tech_power_investment, bat_tech_capacity_investment, transfer_investment, gen_life_extension, bat_life_extension, reservoir_investment, re_energy_ratio, slacks |
| `benders.jl` | 5 families + reused master and dispatch families | theta and day shares in the master, copies in the day subproblems |
| `transmission_dc.jl` | ~10 families | power_flow_by_line, voltage_angle, ploss, converter flows |
| `primary_energy.jl` | ~30 families | fuel supply, transport, storage, hourly storage flows, fuel for power |
| `mga.jl` | ~6 families (MGA-1, MGA-2, SPORES-1..4) | reuses master-problem variables; SPORES-2/3 add 1 scalar each, SPORES-4 adds 2 per investment var |
| `transmission_acopf.jl` | ~10 families (SOC/SDP/QC/VM/ANG/KCL-P/KCL-Q/SL/LS) | w, wr, wi, vm, va, vr, vi_rect, q_gen, q_slack_pos, q_slack_neg |
