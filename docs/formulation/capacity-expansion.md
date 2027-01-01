# Capacity Expansion (Master Problem)


The **Master Problem** (`master_problem.jl`) determines optimal investment and retirement decisions over a multi-year planning horizon by minimizing the net present value (NPV) of total system costs. Representative days approximate operational costs and validate that investment plans are operationally feasible. Notation follows the conventions in the [Formulation Overview](overview.md).

---


## 1. Overview


The Master Problem is a **two-stage linear program** [**[24]**](../reference/bibliography.md#ref24), [**[25]**](../reference/bibliography.md#ref25):

1. **First stage (investment)**: Capacity additions of candidate technologies, battery technologies, transmission and reservoir storage, plus life extension of existing units, across all planning years.
2. **Second stage (operational validation)**: Representative-day dispatch subproblems embedded within the master model to link investment decisions to operational feasibility.

Existing generators and batteries leave service when their age reaches their configured lifetime. Where life extension is on (the system's `life_extension`, or the unit's own, which overrides it; off by default), the model may keep part of that capacity online with continuous **life-extension** variables, charged every year at a fraction of the investment cost. The other units have no such variable, \(X = 0\) in what follows, and from the year they reach their lifetime the days of the operation hold no variable or row of them: no output, no commitment, no reservoir balance and no state of charge. There are no binary decisions, so the formulation stays a pure LP.

The master plans on the dispatch's network: the buses, lines, transformers and converters of the merged systems (`plan_network` in `runner.py`). What a node can build is still decided once per node (§3.1) and shared among its buses. Earlier versions joined the buses of each node into one and the lines between two nodes into one link. The transformers and converters inside a node were lost, so the plan saw congestion that the network does not have, and two grids of different frequency that meet in a node were one.

**Entry point**: `create_master_problem(input; use_representative_days=true)`. With `solver_method: benders` the same problem is solved by Benders decomposition (§11b).

---


## 2. Sets


| Symbol | Description | Source |
|--------|-------------|--------|
| \(\mathcal{Y} = \{1, \ldots, Y\}\) | Planning years | `input.years` |
| \(\mathcal{Y}^{inv} \subseteq \mathcal{Y}\) | Investment-period start years: \(1, 1+p, 1+2p, \ldots\) with \(p\) = `investment_resolution_hours` / 8760 | `years_per_inv_period` |
| \(\mathcal{G}\) | Existing generators | `input.generators` |
| \(\mathcal{K}\), \(\mathcal{K}_{RE} \subseteq \mathcal{K}\) | Candidate technologies; renewable ones | `input.technologies` |
| \(\mathcal{B}\) | Existing batteries | `input.batteries` |
| \(\mathcal{B}^{K}\) | Candidate battery technologies | `input.battery_technologies` |
| \(\mathcal{N} = \{1, \ldots, N\}\) | Buses of the master network (one per node after merging) | `input.network.num_buses` |
| \(\mathcal{T}_d = \{1, \ldots, H\}\) | Time steps within a representative day | `24 / temporal_resolution_hours` |
| \(\mathcal{D}_y\) | Days modelled in year \(y\): the same days of the year for every \(y\), the representative days (the peak-demand day plus days whose mean demand and renewable availability match the year's, [Representative Days](../user-guide/master-problem.md#representative-days)) and the critical days (§8.1b) | `master_day_plan()`, `master_rep_days()` |
| \(\mathcal{S}\) | Demand sectors | `input.sectoral_demand` |
| \(\Sigma\) | Systems (for per-system RE targets) | `input.system_node_ranges` |

---


## 3. Decision Variables

### 3.1 Investment Variables


Investment variables exist only for period-start years \(y \in \mathcal{Y}^{inv}\); the other years of a period share them. \(I_y\) is what enters service in year \(y\): an investment with a construction time has none in the years it cannot be finished by ([§5.1a](#51a-construction-time)).

| Variable | Domain | Units | Description | Julia name |
|----------|--------|-------|-------------|------------|
| \(I^{tech}_{y,k,n}\) | \([0, \bar{I}_{k,n}]\) | MW | Technology capacity investment at node \(n\) (its site) | `tech_investment[y][k][s]` (`tech_inv_y*_t*[n]`) |
| \(I^{bat,P}_{y,k,n}\) | \([0, \bar{I}^{P}_{k,n}]\) | MW | Battery-technology power investment at node \(n\) | `bat_tech_power_investment[y][k][s]` |
| \(I^{bat,E}_{y,k,n}\) | \([0, \bar{I}^{E}_{k,n}]\) | MWh | Battery-technology energy investment at node \(n\) | `bat_tech_capacity_investment[y][k][s]` |
| \(I^{tr}_{y,i,j}\) | \([0, \bar{I}^{tr}_{ij}]\) | MW | Transmission expansion of the corridor between buses \(i < j\), one variable per corridor | `transfer_investment[y][(i,j)]` |
| \(I^{res}_{y,g,n}\) | \(\mathbb{R}_+\) | MWh | Reservoir storage investment (investment-period starts) | `reservoir_investment[y][g]` |

#### Candidate sites

A candidate technology or battery technology is decided once per node that may build it, its **site** (`candidate_sites`, `CandidateSite`): one build variable per investment period, one capacity in service per year (§6.5) and one dispatch variable per step of each representative day. In the candidates' variables and constraints of this document, \(n\) is therefore the site's node, and the Julia containers are indexed by site \(s\), in node order; a node whose limit is 0 has no site and no variable.

On a master network with several buses per node, each bus \(b\) of the node takes a fixed share \(\phi_b\) of the site's build and output:

\[
\phi_b = \frac{f_b}{\sum_{b' \in n} f_{b'}}, \qquad \sum_{b \in n} \phi_b = 1
\]

with \(f_b\) the bus's share of the node's demand (`demand_fraction` of a load bus, 0 for a connection bus; equal shares when no bus of the node carries demand). It is the rule by which the runner lays a node's capacity on its buses for the dispatch (§16.3), so the candidate sits with the node's load. Bus \(b\) receives \(\phi_b P^{tech}_{k,n,t}\) in its power balance (§8.3.1), holds \(\phi_b\) of the site's reserve (§8.3.0), and the results report \(\phi_b\) times the site's build at each bus (a share of 0.001 MW or less goes to the site's largest bus).

A node's data for a candidate (cost, limit, availability profile) are the same at all its buses. One variable per bus would be as many copies of one decision: wherever no line between the node's buses is congested, neither the build nor the dispatch of one copy can be told from another's. Earlier versions held those copies, with a cap on the node's sum (TECH-4); the place of a build inside its node was then arbitrary, and the copies slowed interior-point solvers.

#### Investment zones

Nodes can also be decided together. An **investment zone** is a set of nodes of one synchronous area (`MasterProblemInput.investment_zones`), and the nodes of a zone with room for a candidate form one site. Node \(n\) of zone \(z\) takes the share of the site that its limit is of the zone's, split among its buses as above:

\[
\psi_n = \frac{\bar{I}_{k,n}}{\sum_{m \in z} \bar{I}_{k,m}}, \qquad \phi_b = \psi_{n(b)} \, \frac{f_b}{\sum_{b' \in n(b)} f_{b'}}, \qquad \bar{I}_{k,z} = \sum_{n \in z} \bar{I}_{k,n}
\]

so the site's limit is the sum of its nodes' limits and a zone at its limit fills each node to its own. The site's other data are the share-weighted means of its nodes': the availability \(\alpha_{k,z,t} = \sum_{n \in z} \psi_n \, \alpha_{k,n,t}\), the investment, fixed and variable costs, the efficiencies, the lifetime and the degradation rate. It is the rule by which PyPSA aggregates the generators of a cluster of buses (`p_nom_max` summed; `p_max_pu`, `capital_cost`, `marginal_cost` and `efficiency` capacity-weighted), the capacity that weights a candidate being its limit. A limit other than the one that sets the shares (the energy of a battery technology, shared as its power) is \(\min_{n \in z} \bar{E}_{k,n} / \psi_n\), the largest build that leaves every node within its own limit (`site_limit`). An offer curve that differs among the zone's nodes becomes the merit order of their segments, each at its bus's share (`site_curve_segments`).

Unlike a clustered network, the master's network stays whole: each node receives \(\psi_n\) of the zone's build and output on its own buses, and the lines inside the zone keep their limits. Inside a zone the master sees one profile, the zone's mean; each node's own profile returns in the dispatch, where its share of the build is a unit with that node's data. A node in no zone is a site of its own.

Zones answer the case the per-node decision leaves open: many nodes of one uncongested area with like data for a candidate, whose builds are again copies of one decision.

The configuration gives the zones as a number, as lists, or both (`esfex.investment_zones`). `master_problem.investment_zones` \(= N\) shares \(N\) zones among the synchronous areas \(a\) of each system (the nodes joined by AC lines or transformers, PyPSA's `sub_network`), whole numbers \(N_a\) between 1 and the area's nodes that minimise \(\sum_a (N_a - N \, d_a)^2\), with \(d_a\) the area's share of the demand; the nodes of an area are then grouped into its \(N_a\) zones by k-means on their coordinates, each node weighted by its demand scaled to whole numbers from 1 to 100. Both steps are those of PyPSA-Eur's `cluster_network` (`n_clusters`, algorithm `kmeans`, weights by load). A system's own `investment_zones` lists are taken as written in place of the automatic zones of that system, after checking that each lies inside one synchronous area. The virtual node of a [development zone](../user-guide/development-zones.md) joins no investment zone.

### 3.2 Life Extension, RE Tracking and Slack Variables


| Variable | Domain | Units | Description | Julia name |
|----------|--------|-------|-------------|------------|
| \(X_{y,g,n}\) | \([0, \bar{P}_{g,n}(1-\delta_{g,n})^{a}]\) | MW | Capacity of generator \(g\) kept past its lifetime (units that may be extended only) | `gen_life_extension` (`gen_life_ext_*`) |
| \(X^{bat}_{y,b,n}\) | \([0, \bar{P}^{bat}_{b,n}]\) | MW | Battery power kept past its lifetime (batteries that may be extended only) | `bat_life_extension` (`bat_life_ext_*`) |
| \(\rho_{\sigma,y}\) | \(\geq 0\) | -- | Renewable generation of system \(\sigma\) over its demand, the share the growth cap is measured on (RE-2b; not the RE share of RE-2; an expression of the day variables except in the Benders master) | `re_energy_ratio[(σ,y)]` |
| \(s^{re}_{\sigma,y}\) | \(\mathbb{R}_+\) | MWh/yr | Renewable energy missing from system \(\sigma\)'s RE target | `slack_re_target[(0,σ,y)]` (scenario \(\omega\): `[(ω,σ,y)]`) |
| \(s^{grow}_{\sigma,y}\) | \(\mathbb{R}_+\) | MWh/yr | Renewable energy system \(\sigma\) uses above its growth cap (RE-3b) | `slack_re_cap_s{σ}_y{y}` (`model.ext[:re_cap_slack]`) |
| \(Z_{\sigma,y}\) | \(\mathbb{R}_+\) | MWh/yr | Curtailment of system \(\sigma\) above its annual limit (CURT-1), at \(c^{CU,exc}\) | `curtailment_excess_s{σ}_y{y}` (`model.ext[:curtailment_excess]`) |
| \(s^{cap}_{y,n}\) | \(\mathbb{R}_+\) | MW | Capacity adequacy shortfall per node | `slack_capacity[(y,n)]` |
| \(s^{bud}_y\) | \(\mathbb{R}_+\) | \$ | Spending over the annual budget (overnight investment; with `budget_scope: total`, plus the year's operating cost) | `slack_budget[y]` |

Life-extension variables exist only for years in which the unit is past its lifetime.

### 3.3 Representative Day Operational Variables


For each year \(y\) and representative day \(d\), a set of dispatch variables is created by `create_day_ps_vars!()` (the same `PowerSystemVariables` structure as the operational dispatch, with names prefixed `op_y{y}_d{d}`), plus the candidate-technology variables:

| Variable | Domain | Units | Description | Julia name |
|----------|--------|-------|-------------|------------|
| \(P^{day}_{g,n,t}\) | \(\mathbb{R}_+\) | MW | Existing generator output | `gen_output[g,n,t]` |
| \(P^{tech}_{k,n,t}\) | \(\mathbb{R}_+\) | MW | Technology output at its site of node \(n\) | `tech_out_y*_d*[k,n,t]` |
| \(P^{ch,day}_{b,n,t}\), \(P^{dis,day}_{b,n,t}\), \(E^{day}_{b,n,t}\) | \(\mathbb{R}_+\) | MW, MWh | Existing battery charge, discharge, SOC | `bat_charge`, `bat_discharge`, `bat_soc` |
| \(P^{bt,ch}_{k,n,t}\), \(P^{bt,dis}_{k,n,t}\), \(E^{bt}_{k,n,t}\) | \(\mathbb{R}_+\) | MW, MWh | Battery-technology charge, discharge, SOC at its site of node \(n\) | `bat_tech_ch/dis/soc_y*_d*[k,n,t]` |
| \(CU^{day}_{n,t}\) | \(\mathbb{R}_+\) | MW | Curtailment of existing renewables per node | `curtailment[n,t]` |
| \(L^{day}_{n,t}\) | \(\mathbb{R}_+\) | MW | Load shedding per bus | `load_shed[n,t]` |
| \(f^{day}_{\ell,t}\) | \(\mathbb{R}\) | MW | Line flow (DC power flow) | `pf_*` |
| \(L^{sec,day}_{s,n,t}\) | \(\mathbb{R}_+\) | MW | Sectoral loss of load | `loss_of_load_sectoral[s][n,t]` |
| \(r^{sta}, r^{dyn}, \lambda^{sta}, \lambda^{dyn}\) | \(\mathbb{R}_+\) | MW | Reserves and reserve shortfalls per node | `reserve_*` |
| \(H^{day}_t\) | \(\mathbb{R}_+\) | MW-s | Inertia shortfall | `loss_of_inertia[t]` |

Reservoir level, spillage and pumping variables are added for reservoir units.

---


## 4. Parameters

### 4.1 Generator and Technology Parameters


| Symbol | Units | Description | Julia field |
|--------|-------|-------------|-------------|
| \(\bar{P}_{g,n}\) | MW | Rated power of an existing generator | `gen.rated_power[n]` |
| \(c^{inv}_{g,n}\) | \$/MW | Investment cost of an existing generator (used to price life extension; the candidate technology's when 0, see OBJ-3b) | `gen.invest_cost[n]` |
| \(c^{inv}_{k,n}\) | \$/MW | Technology investment cost | `tech.invest_cost[n]` |
| \(\bar{I}_{k,n}\) | MW | Maximum cumulative technology investment | `tech.invest_max[n]` |
| \(\tau_{g,n}\), \(\tau_{k,n}\) | years | Lifetime | `life_time[n]` |
| \(\Lambda_k\) | years | Construction time of an investment (whole years, 0 by default) | `lead_time` of the technology, battery technology, converter or electrolyzer, `corridor_lead_time`, `gen.reservoir_lead_time`, `master_fuel_lead_time` |
| \(a^0_{g,n}\) | years | Age of an existing unit in the first year; negative when it enters service later (`in_service_year`) | `gen.initial_age[n]` |
| \(\delta_{g,n}\), \(\delta_{k,n}\) | [0,1] | Annual degradation rate | `degradation_rate[n]` |
| \(\alpha_{g,t,n}\) | [0,1] | Availability factor | `availability[t,n]` |
| \(c^{fuel}_{g,n}\) | \$/MWh | Fuel cost in year \(y\): `fuel_cost` × \((1 + g^{price}_f)^{y - y_0}\) when the unit's `fuel` \(f\) is in the `fuels` block (its `price_growth_rate`, from the run's first year \(y_0\), also for a myopic year's master; candidate technologies alike), else `fuel_cost`. With primary energy on, fuel-coupled units pay the fuel price through the fuel balance instead (§8.3.12) | `year_master_input(input, y).generators[g].fuel_cost[n]` |
| \(c^{fix}_{g,n}\), \(c^{fix}_{k,n}\) | \$/MW/year | Fixed O&M cost, on the power in service (OBJ-3b) | `fixed_cost[n]` |
| \(c^{maint}_{g,n}\) | \$/MWh | Maintenance cost | `gen.maintenance_cost[n]` |
| \(c^{CO_2}_g\) | \$/MWh | Carbon cost: `co2_cost` × the emission factor of the unit's fuel (per MWh of fuel) / the unit's rated efficiency | `co2_cost_per_mwh(input, gen, n)` |
| \(c^{dec}_{g,n}\) | \$/MW | Decommissioning cost | `gen.decommissioning_cost[n]` |
| \(\kappa^{risk}_{g,n}\) | [0,1] | Risk coefficient: expected share of the year in service despite natural hazards, a factor on the unit's availability in every hour ([RISK-18a](risk-resilience.md#61-hazard-aware-capacity-constraints)) | `risk_coefficient[n]` |

### 4.2 Battery Parameters


| Symbol | Units | Description | Julia field |
|--------|-------|-------------|-------------|
| \(\bar{P}^{bat}_{b,n}\) | MW | Max discharge power of an existing battery | `bat.max_discharge_power[n]` |
| \(\bar{E}_{b,n}\) | MWh | Energy capacity of an existing battery | `bat.capacity[n]` |
| \(\eta^{ch}\), \(\eta^{dis}\) | [0,1] | Charge and discharge efficiency | `charge_efficiency[n]`, `discharge_efficiency[n]` |
| \(c^{inv,P}_{k,n}\), \(c^{inv,E}_{k,n}\) | \$/MW, \$/MWh | Battery-technology power and energy investment cost | `invest_cost_power[n]`, `invest_cost_capacity[n]` |
| \(h^{min}_{k}\), \(h^{max}_k\) | hours | Minimum and maximum duration of a battery technology | `min_duration_hours`, `max_duration_hours` |
| \(c^{\text{thr}}_{b,n}\) | \$/MWh | Throughput degradation cost | `bat.throughput_degradation_cost[n]` |

### 4.3 System Parameters


| Symbol | Units | Description | Julia field |
|--------|-------|-------------|-------------|
| \(r\) | [0,1] | Discount rate | `input.discount_rate` |
| \(\bar{B}\) | \$ | Max investment budget per investment period (`max_annual_investment`); with `budget_scope: total` it also covers the year's operating cost (BUD-2) | `input.max_annual_investment`, `input.budget_total` |
| \(\rho^{target}\) | [0,1] | Target RE penetration (final year) | `input.target_re_penetration` |
| \(\rho^{init}_\sigma\) | [0,1] | Initial RE penetration of system \(\sigma\) | `initial_re_penetration` / `system_node_ranges[σ].initial_re` |
| \(\Delta\rho^{min}\), \(\Delta\rho^{max}\) | [0,1] | Minimum and maximum annual RE increment | `input.min_re_increment`, `input.max_re_increment` |
| \(M_{res}\) | -- | Reserve margin multiplier, with `planning_reserve` on | `input.reserve_margin` (default 1.15) |
| \(\phi^{ext}\) | -- | Life-extension cost factor | `input.life_extension_cost_factor` |
| \(c^{VOLL}\) | \$/MWh | Value of lost load penalty | `input.loss_of_load_penalty` |
| \(c^{CU}\) | \$/MWh | Curtailment cost | `input.curtailment_cost` |
| \(c^{fre}\) | \$/MWh | Price of a MWh missing from an RE target (`penalties.fre_penetration_loss`, the dispatch's; 100 \$/MWh when not positive) | `input.fre_penetration_loss_penalty` (`re_shortfall_penalty`) |
| \(L_u\) | years | Economic lifetime of build \(u\) (table in §5.1; 40 years where the input has none) | `life_time`, `DEFAULT_ASSET_LIFETIME` |
| \(\pi^{bud}\) | \$/\$ | Price of a \$ over the annual budget (`penalties.investment_budget_violation`, 10 by default) | `input.budget_slack_penalty` |
| \(c^{cap}_{y,n}\) | \$/MW | Price of a MW of adequacy shortfall: \(c^{VOLL}\) × the node's peak hours (§5.3) | `adequacy_slack_penalty` |
| \(\bar{\kappa}\) | [0,1] | Maximum curtailment ratio | `input.max_curtailment_ratio` (default 0.05) |
| \(c^{CU,exc}\) | \$/MWh | Price of a MWh/yr of curtailment above the annual limit: max(10⁴, 100 × the dearer of the RE shortfall price and \(c^{CU}\)) (CURT-1) | `curtailment_excess_penalty` |
| \(D_r\) | -- | Representative days selected per year: `representative_days_per_year`, or fewer when the minimum separation or the data leave no more (a warning says so) | `length(master_rep_day_offsets(input))` |
| \(\omega_d\) | days | Days of the year modelled day \(d\) stands for: \((H_{year}/24)/D_r\) without critical days; for a critical day, the days of the year nearest to it, the rest shared by the representative days (§8.1b) | `rep_day_weights`, `master_day_plan` |

---


## 5. Objective Function


**Julia function**: `build_master_objective!(model, vars, input)`

The objective minimizes the NPV of total system costs over the planning horizon:

\[
\min \; Z = C^{inv} + \sum_{y=1}^{Y} \frac{C^{asset}_y + C^{op}_y}{(1+r)^{y-1}} + C^{slack} \tag{OBJ-1}
\]

### 5.1 Investment Cost (Annuities)


**Julia functions**: `build_investment_cost_expression`, `master_investment_terms`, `capital_recovery_factor`, `annuity_years`

Every MW (or MWh) built pays an annuity, the capital recovery factor times its overnight cost, in every year of the horizon in which it is in service:

\[
C^{inv} = \sum_{u} c_u \, I_u \, \mathrm{CRF}(r, L_u) \sum_{y = y_u}^{\min(Y,\; y_u + \lceil L_u \rceil - 1)} \frac{1}{(1+r)^{y-1}} \tag{OBJ-2}
\]

\[
\mathrm{CRF}(r, L) = \frac{r (1+r)^{L}}{(1+r)^{L} - 1}, \qquad \mathrm{CRF}(0, L) = \frac{1}{L} \tag{OBJ-3}
\]

where \(u\) runs over the investment variables, \(I_u\) is the amount built in year \(y_u\) (an investment-period start), \(c_u\) its overnight cost per unit and \(L_u\) its economic lifetime:

| Build | \(I_u\) | \(c_u\) | \(L_u\) |
|---|---|---|---|
| Technology | \(I^{tech}_{y,k,n}\) (MW) | `invest_cost` | technology `lifetime` |
| Battery technology | \(I^{bat,P}_{y,k,n}\) (MW), \(I^{bat,E}_{y,k,n}\) (MWh) | `invest_cost_power`, `invest_cost_energy` | battery technology `lifetime` |
| Transmission, once per corridor | \(I^{tr}_{y,\{i,j\}}\) (MW) | \(\max(c^{tr}_i, c^{tr}_j)\) | 40 years (`DEFAULT_ASSET_LIFETIME`; lines have no lifetime field) |
| Reservoir | \(I^{res}_{y,g,n}\) (MWh) | `reservoir_invest_cost` | the generator's `life_time` |
| Converter | \(I^{conv}_{y,c}\) (MW) | `invest_cost` | `life_time` |
| Fuel storage, route capacity, electrolyzer | §8.3.12 | §8.3.12 | storage and transport `lifetime` of the fuel infrastructure (defaults 30 and 20 years), electrolyzer `life_time` (40 years when 0) |

The years summed are those in which the build is in service: from its build year while its age is below \(L_u\), the same years in which its capacity reaches the representative days (CUM-1b). Each payment is discounted like the operating cost of its year. Nothing is paid after the horizon and nothing is credited back, as in GenX and PyPSA. A build in the last year pays one annuity, so it is judged on the years it serves. A build whose lifetime fits in the horizon pays annuities worth \((1+r)\) times its overnight cost discounted to the build year, because its first payment falls in the build year. With investment periods of several years, a period's build pays from the period's first year. A stochastic scenario scales \(c_u\) by its investment-cost multipliers and discounts at its own rate (STOCH-1). Earlier versions charged the whole overnight cost in the build year with no residual value. A unit built late in the horizon then carried its full cost for a few years of service and was rarely built. The annual budget (BUD-1) still limits the overnight cost committed in each year.

\(I^{conv}_{y,c}\) is the MW added to AC/DC or frequency converter \(c\) (`converter_investment`), up to its `invest_max_power` over the horizon, at its `invest_cost` (\$/MW). Like the dispatch, a converter does not age: its capacity is `rated_power_mva` plus everything built so far, and the built MW reach the dispatch as added rated power from the year they are built.

Existing generators and batteries have no investment variable; their capacity is fixed (§6). With primary energy on, the master also builds fuel storage, route transport capacity and electrolyzers (§8.3.12, within the limits of [Primary Energy](primary-energy.md) PE-5d); the operational dispatch builds none and uses the master's builds as existing capacity.

### 5.1a Construction Time


**Julia functions**: `build_starts`, `outlay_years`, `construction_interest_factor`, `corridor_lead_time`, `master_fuel_lead_time`, `construction_times`

Whatever the master builds may take \(\Lambda_k\) whole years to build:

| Investment \(k\) | \(\Lambda_k\) |
|---|---|
| Technology, battery technology | its `lead_time` |
| Corridor between two buses (lines, transformers) | the longer of its two ends' `transference_lead_time`, as it costs the higher of their two costs |
| Inter-system link | its own `lead_time`; of several links between the same two nodes, the longest of those that can grow |
| AC/DC or frequency converter, electrolyzer | its `lead_time` |
| Reservoir expansion | the generator's `reservoir_lead_time` |
| Fuel storage, fuel route | the `lead_time` of the fuel in `fuel_infrastructure`, beside its `lifetime` |

The variables stay the MW (MWh, fuel units) that enter service in year \(y\), so the decision falls in year \(y - \Lambda_k\), and three things follow.

**It enters later.** The run decides nothing before its first year, so nothing enters before \(\Lambda_k\) years have passed:

\[
I_{y,k,n} \text{ exists only for } y \in \mathcal{Y}^{inv}_k = \{\, y \in \mathcal{Y}^{inv} : y > \Lambda_k \,\} \tag{LT-1}
\]

In the years before, the master has no variable of any kind for it: a technology has no build, no dispatch and no firm capacity; a line, a reservoir, a converter or a tank that exists stays at the size it has; a candidate line of 0 MW carries nothing and gives no import to the adequacy rows. With investment periods of several years a build enters at a period start, so the first one is the first period start after \(\Lambda_k\) years. An investment with \(\Lambda_k \geq Y\) is never built, and the run says so in a warning. Everything written over \(\mathcal{Y}^{inv}\) for the builds of \(k\) (CUM-1b to CUM-5, TECH-1 to TECH-6, PE-5d) is over \(\mathcal{Y}^{inv}_k\).

**Its cost is spent while it is built**, in equal parts over the years of construction:

\[
\mathcal{O}_k(y) = \begin{cases} \{y - \Lambda_k, \dots, y - 1\} & \Lambda_k > 0 \\ \{y\} & \Lambda_k = 0 \end{cases}, \qquad \text{outlay of } c_k I_{y,k,n} \text{ in year } y' \in \mathcal{O}_k(y) = \frac{c_k I_{y,k,n}}{\max(\Lambda_k, 1)} \tag{LT-2}
\]

**It pays interest until it enters.** The money spent in year \(y - j\) has grown by \((1+r)^j\) when the build enters, and the annuities of OBJ-2 repay that sum instead of the overnight cost:

\[
c_u \rightarrow c_u \, \varphi_k, \qquad \varphi_k = \frac{1}{\Lambda_k} \sum_{j=1}^{\Lambda_k} (1+r)^j \quad (\varphi_k = 1 \text{ if } \Lambda_k = 0) \tag{LT-3}
\]

This is the interest during construction, at the system's discount rate (a stochastic scenario: at its own). At 5 % it adds 5 % to the cost for one year of construction, 10.3 % for three and 19.0 % for six. The annuities are still paid from the year of entry, and with a zero rate \(\varphi_k = 1\).

TIMES models the same with a negative `NCAP_ILED`, whose cost is spread over the construction years and carries interest to the start of operation. Units already under construction are not decisions: they are existing units with an `in_service_year` ([Units under construction](../user-guide/configuration.md#units-under-construction)). The Benders master does not model \(\Lambda_k > 0\), and the run stops with an error.

**In a myopic run** each year \(y\) has its own one-year master, which chooses what enters service in \(y\). With a construction time that means a build ordered in year \(y - \Lambda_k\) (`years_before`, the years of the run planned before \(y\)):

- it exists only for \(y > \Lambda_k\), counted from the first year of the run (LT-1), and pays the interest of LT-3;
- its outlay (LT-2) falls in years whose own plan is already made, so it is limited by what each of them left of its budget, \(\bar{B}^{left}_{y'}\) (`budget_left_before`), which counts what the plans of \(y'\) and of the years up to \(y - 1\) spent in \(y'\):

\[
\sum_{k \,:\, y' \in \mathcal{O}_k(y)} \frac{c_k I_{y,k}}{\Lambda_k} \leq \bar{B}^{left}_{y'} + s^{bud}_{y'} \qquad \forall\, y' \in \{y - \max_k \Lambda_k, \dots, y - 1\} \tag{LT-4}
\]

These are the rows `budget_y1_before{k}`, \(k\) years before \(y\). The sum of the yearly plans then spends in no year more than BUD-1 allows, as in perfect foresight, but the plans of the earlier years come first. Each master still sees one year: it chooses for year \(y\) as if the demand and costs of that year had been known \(\Lambda_k\) years before. TIMES works this way too: with its negative lead time "the construction of the technology starts before the year the investment decision is made", which its documentation calls "especially needed" in the time-stepped version (limited foresight).

### 5.1b Existing-Asset Costs


\[
C^{asset}_y = \sum_{g,n} \phi^{ext} c^{inv}_{g,n} X_{y,g,n} + \sum_{b,n} \phi^{ext} c^{inv,P}_{b,n} X^{bat}_{y,b,n} + C^{dec}_y + C^{fix}_y \tag{OBJ-3b}
\]

\[
C^{fix}_y = \sum_{g,n} c^{fix}_{g,n} \bar{P}^{cum}_{y,g,n} + \sum_{k,n} c^{fix}_{k,n} \bar{P}^{tech}_{y,k,n} + \sum_{b,n} c^{fix}_{b,n} \hat{P}^{bat}_{y,b,n} + \sum_{k,n} c^{fix}_{k,n} \hat{P}^{bt}_{y,k,n} \tag{OBJ-3c}
\]

\(C^{fix}_y\) is the fixed O&M of the capacity in service in year \(y\), each unit at its `fixed_cost` (\$/MW/year), whether or not it runs: existing generators within their lifetime at their degraded power, their life-extended MW after it (CUM-1), the technology MW built, degraded and not yet retired (CUM-1b), \(\hat{P}^{bat}_{y,b,n}\), an existing battery's rated `MaxDischargePower` within its lifetime (its life-extended MW after it, CUM-2), and \(\hat{P}^{bt}_{y,k,n}\), the rated power built from each battery technology and not yet retired (CUM-3 without its degradation factor): a battery's fixed O&M is on its rated power, built or existing, not on its degraded power. The dispatch charges the same cost prorated to each window (OBJ-1a and OBJ-3c of the [Operational Dispatch](operational-dispatch.md)): the master's yearly fixed O&M is \(H_{year}/(T\Delta t)\) times a window's. A battery the master built reaches the dispatch at its degraded power, with its `fixed_cost` scaled by rated / degraded power so that it still pays on the rated power. Built converter capacity also pays its `fixed_cost` (\$/MW/year) every year, included in \(C^{asset}_y\). The Benders master has the same \(C^{asset}_y\). Fixed O&M was charged per MWh generated in \(C^{day}\) in earlier versions.

Every MW kept past its lifetime pays \(\phi^{ext}\) (`life_extension_cost_factor`) times its investment cost each year. \(C^{dec}_y\) is the decommissioning cost: in a unit's first retirement year, \(c^{dec}\) times its (degraded) capacity minus the extended capacity; in later years, \(c^{dec}\) times the drop in extended capacity, \(X_{y-1} - X_y\).

Where an existing unit's investment cost is 0 at a node (the Studio default), \(c^{inv}\) is taken from the unit's candidate when the master input is built (`life_extension_invest_costs` in `bridge/adapters.py`): for a generator, the technology with the same `fuel` and `type` (the one its `technology` field names if several match, else the first in configuration order); for a battery, the battery technology its `technology` field names, else the first battery technology (`invest_cost_power`). In a multi-system run, where keys are `{system}__{key}`, the candidate comes from the unit's own system and its cost at the unit's own nodes. A unit with no candidate, or whose candidate has no cost at one of its nodes, keeps \(c^{inv} = 0\) there, so its extension is free; a warning names it once per run.

### 5.2 Operational Cost


Operational costs come from the representative day subproblems, scaled to a year:

\[
C^{op}_y = \Delta t \sum_{d \in \mathcal{D}_y} \omega_d \, C^{day}_{y,d} \tag{OBJ-4}
\]

where \(\Delta t\) is `temporal_resolution_hours` and \(\omega_d\) the days of the year day \(d\) stands for. Without critical days every representative day stands for \((H_{year}/24)/D_r\) days, with \(H_{year}\) the hours of the first year (`hours_per_year[1]`, always 8760: every modelled year has 8760 h, leap years included) and \(D_r\) the days actually selected (`rep_day_scaling`); dividing by `representative_days_per_year` when fewer could be selected underweighted every cost and energy of the year. A critical day stands for the days of the year nearest to it and the representative days share the rest (§8.1b). The cost for each representative day is (from `day_operational_cost`):

\[
\begin{aligned}
C^{day}_{y,d} = \sum_{t=1}^{H} \Big[ & \sum_{g,n} \left(c^{fuel}_{g,n} + c^{maint}_{g,n} + c^{CO_2}_g\right) P^{day}_{g,n,t} + \sum_{k,n} \left(c^{fuel}_{k,n} + c^{maint}_{k,n} + c^{CO_2}_k\right) P^{tech}_{k,n,t} \\
& + c^{VOLL} \sum_{n} L^{day}_{n,t} + c^{CU} \Big( \sum_n CU^{day}_{n,t} + \sum_{k \in \mathcal{K}_{VRE},n} \left( \bar{P}^{tech}_{y,k,n} \alpha_{k,t',n} - P^{tech}_{k,n,t} \right) \Big) \\
& + \sum_{b,n} \left( c^{maint}_{b,n} (P^{ch,day}_{b,n,t} + P^{dis,day}_{b,n,t}) + c^{\text{thr}}_{b,n} P^{dis,day}_{b,n,t} \right) \\
& + \sum_{k,n} \left( c^{maint}_{k,n} (P^{bt,ch}_{k,n,t} + P^{bt,dis}_{k,n,t}) + c^{\text{thr}}_{k,n} P^{bt,dis}_{k,n,t} \right) \\
& + c^{r,sta} \sum_n \lambda^{sta}_{n,t} + c^{r,dyn} \sum_n \lambda^{dyn}_{n,t} + c^{ine} H^{day}_t \Big]
\end{aligned} \tag{OBJ-5}
\]

Curtailment pays \(c^{CU}\) as in the dispatch: that of the existing renewables, \(CU^{day}\), and that of the candidate variable renewable technologies (\(\mathcal{K}_{VRE}\)), their capacity in service times their availability less their output. The cost does not depend on the annual curtailment limit (§8.3.6): with `max_curtailment_ratio: 1.0` there is no limit and the curtailment is still paid.

\[
\quad + \sum_{t=1}^{H} \sum_{s \in \mathcal{S}} \sum_{n} c^{VOLL} \cdot (\kappa_s - 1) \cdot L^{sec,day}_{s,n,t} \tag{OBJ-6}
\]

\[
\quad + \sum_{t=1}^{H} \Big[ \sum_{c} c^{var}_c \left(P^{c,1}_{c,t} + P^{c,2}_{c,t}\right) + \sum_{\ell} c^{flow}_\ell \, |f^{day}_{\ell,t}| \Big] + \frac{1}{\Delta t} \sum_{g,n,t} \frac{c^{su}_{g,n}}{\bar{P}_{g,n}} \, SU_{g,n,t} \tag{OBJ-6a}
\]

OBJ-6a is the converters' variable cost on the power they carry in either direction (plus the constant standby term of the dispatch), the flow cost of inter-system links (§8.3.9) and the start-ups of §8.3.10 (an event, not energy: the \(1/\Delta t\) cancels the step length of OBJ-4). The CO2 budget violation of §8.3.11 is added to \(C^{op}_y\) once per year at each system's penalty, and so are the RE-target shortfall \(c^{fre} s^{re}_{\sigma,y}\) of RE-2, the renewable energy above the growth cap \(c^{VOLL} s^{grow}_{\sigma,y}\) of RE-3b and the curtailment above the annual limit \(c^{CU,exc} Z_{\sigma,y}\) of CURT-1. The per-step slack \(\lambda^{fre}\) of OBJ-5 is in no master constraint and stays 0.

where \(\kappa_s\) is the criticality weight for sector \(s\). The sectoral shed \(L^{sec,day}\) is part of \(L^{day}\) (SEC-2), which OBJ-5 already charges at VOLL; OBJ-6 adds the criticality premium, so a sector's shed MWh costs \(c^{VOLL} \kappa_s\), and the unclassified remainder \(L^{day}_{n,t} - \sum_s L^{sec,day}_{s,n,t}\) gets the premium \(c^{VOLL} (m_{n,t} - 1)\), where \(m_{n,t}\) is the demand-weighted mean of the sector criticalities at the bus's parent node in that hour (1 where no sector has demand), as in the dispatch (OBJ-4a). The carbon cost is the one the dispatch charges, so a carbon price shifts the plan towards lower-emission units. Batteries pay their `maintenance_cost` on every MWh charged and discharged and their throughput cost on discharge, as in the dispatch; for battery technologies (\(k\)) these are the technology's `maintenance_cost` and `throughput_degradation_cost`. When `max_curtailment_ratio` < 1, the curtailment of candidate renewable technologies, \(\sum (\text{capacity} \cdot \alpha - P^{tech})\), is charged at \(c^{CU}\) as well. All of \(C^{day}\) is scaled to the year the same way (OBJ-4, or \(\Delta t \cdot w_p\) for a TSAM period of weight \(w_p\)), in the monolithic, TSAM, multi-system and stochastic masters and in the Benders subproblems ([§11b](#11b-benders-decomposition)).

!!! note "PWL cost curves in the master problem"
    When existing generators have a `fuel_cost_curve` configured, the representative day operational cost (OBJ-5) uses the same piecewise-linear (PWL) fuel cost decomposition as the operational dispatch formulation (see [Operational Dispatch -- PWL Fuel Cost](operational-dispatch.md#311-piecewise-linear-pwl-fuel-cost-decomposition)). The same applies to existing batteries with `discharge_cost_curve`, which then replaces the throughput cost, and to candidate technologies with a `fuel_cost_curve`: on every bus of its node, the technology's output \(P^{tech}_{k,n,t}\) is split into segments, segment \(j\) capped at \(f_j \cdot\) cumulative capacity \(\cdot\, \alpha_{k,n,t}\) (`tech_seg_cap_t*_b*_k*_ts*`) and charged its own marginal cost instead of the flat `fuel_cost`, as the dispatch prices the generator the technology becomes. The Benders subproblems do the same, and their cuts include the segment caps in the capacity gradient.

### 5.3 Slack Penalties


**Julia function**: `master_slack_cost(vars, input)`

\[
C^{slack} = \sum_{y=1}^{Y} \frac{\pi^{bud} \, s^{bud}_y + \sum_{n \in \mathcal{N}} c^{cap}_{y,n} \, s^{cap}_{y,n}}{(1+r)^{y-1}}, \qquad c^{cap}_{y,n} = c^{VOLL} \, |\mathcal{T}^{peak}_{y,n}| \, \Delta t \tag{OBJ-7}
\]

- **Budget** (`penalties.investment_budget_violation`, \(\pi^{bud}\), 10 by default): every \$ over the annual budget costs \(\pi^{bud}\) \$, so the budget binds unless keeping it would cost more than \(\pi^{bud}\) times the overspend (for example load shed at VOLL).
- **Capacity adequacy** (`adequacy_slack_penalty`): a MW missing at the peak is priced as load not served in each hour of the node's peak period \(\mathcal{T}^{peak}_{y,n}\), the steps CAP-1 takes as the peak (the top 10 % of the year's demand, about 876 hours). This is above the yearly cost of any firm capacity, so the slack is used only when no build can close the gap.
- **RE target**: the shortfall \(s^{re}_{\sigma,y}\) is an operating cost of the year, at \(c^{fre}\) per MWh (RE-2).
- **RE growth cap**: existing renewables above the cap are curtailed at `curtailment_cost` (RE-3c); what cannot be curtailed, \(s^{grow}_{\sigma,y}\), is an operating cost of the year at VOLL per MWh (RE-3b, `re_cap_penalty`).
- **Curtailment limit**: curtailment above the annual limit, \(Z_{\sigma,y}\), is an operating cost of the year at \(c^{CU,exc}\) (CURT-1).

No slack makes the master infeasible. In a stochastic master the budget and adequacy slacks are first-stage and are discounted at the base rate. Earlier versions priced the budget and adequacy slacks, and a redundant yearly RE-ratio slack, at a generic `slack_penalty` of 1 M\$ per unit: every \$ over the budget cost 1 \$, so the budget did not constrain the plan.

---


## 6. Cumulative Capacity Expressions


For each unit and bus, the capacity available in year \(y\) combines existing (degraded) capacity, life-extended capacity and invested capacity, each subject to age-based retirement. The capacities are built inline where they are used (`add_day_operational_constraints!`, `add_capacity_adequacy_constraints!`), and the built capacities reach the hourly rows through per-year state variables (§6.5). `build_cumulative_capacity_expressions()` evaluates the same expressions, with the investment sums, for the fixed O&M in the objective.

### 6.1 Existing Generators


\[
\bar{P}^{cum}_{y,g,n} = \begin{cases} 0 & a_{y,g,n} < 0 \\ \bar{P}_{g,n} (1 - \delta_{g,n})^{a_{y,g,n}} & 0 \leq a_{y,g,n} < \tau_{g,n} \\ X_{y,g,n} & \text{otherwise} \end{cases}, \qquad a_{y,g,n} = a^0_{g,n} + y - 1 \tag{CUM-1}
\]

### 6.2 Candidate Technologies


\[
\bar{P}^{tech}_{y,k,n} = \sum_{\substack{y' \in \mathcal{Y}^{inv},\, y' \leq y \\ y - y' < \tau_{k,n}}} (1 - \delta_{k,n})^{y-y'} \, I^{tech}_{y',k,n} \tag{CUM-1b}
\]

The conditions on age are evaluated at model construction time, so no binary variables are needed.

### 6.3 Batteries


Existing batteries degrade as the operational dispatch degrades them in the same year (BAT-1 of the [Operational Dispatch](operational-dispatch.md)): power and energy by \((1 - \delta_{b,n})^{a_{y,b,n}}\), with the age \(a_{y,b,n} = a^0_{b,n} + y - 1\) of CUM-1. Past their lifetime their power is the life-extension variable, at most the degraded power, \(0 \leq X^{bat}_{y,b,n} \leq \bar{P}^{bat}_{b,n} (1 - \delta_{b,n})^{a_{y,b,n}}\), and their energy keeps the original energy-to-power ratio:

\[
\bar{P}^{bat,cum}_{y,b,n} = \begin{cases} \bar{P}^{bat}_{b,n} (1 - \delta_{b,n})^{a_{y,b,n}} & a_{y,b,n} < \tau_{b,n} \\ X^{bat}_{y,b,n} & \text{otherwise} \end{cases}, \qquad \bar{E}^{cum}_{y,b,n} = \begin{cases} \bar{E}_{b,n} (1 - \delta_{b,n})^{a_{y,b,n}} & a_{y,b,n} < \tau_{b,n} \\ X^{bat}_{y,b,n} \, \bar{E}_{b,n} / \bar{P}^{bat}_{b,n} & \text{otherwise} \end{cases} \tag{CUM-2}
\]

`battery_power_in_service` and `battery_energy_in_service` hold CUM-2, and every master row on an existing battery's size uses them: the day's (or TSAM period's) charge, discharge and SOC bounds, the TSAM boundary SOC, the firm capacity (CAP-5), the reserve headroom and the reported capacity. The fixed O&M stays on the rated `MaxDischargePower` within the lifetime, as the dispatch charges it (OBJ-3c). Earlier versions did not degrade existing batteries in the master, so the plan counted on more storage than the dispatch of the same year had.

Battery technologies accumulate their investments, each degraded by its age from its build year at the technology's `degradation_rate` \(\delta_{k,n}\), as candidate technologies (CUM-1b) and as an existing battery of the same age (CUM-2):

\[
\bar{P}^{bt}_{y,k,n} = \sum_{\substack{y' \in \mathcal{Y}^{inv},\, y' \leq y \\ y - y' < \tau_{k,n}}} (1 - \delta_{k,n})^{y-y'} \, I^{bat,P}_{y',k,n}, \qquad \bar{E}^{bt}_{y,k,n} = \sum_{\substack{y' \in \mathcal{Y}^{inv},\, y' \leq y \\ y - y' < \tau_{k,n}}} (1 - \delta_{k,n})^{y-y'} \, I^{bat,E}_{y',k,n} \tag{CUM-3}
\]

A build is age 0 in its build year. `bat_tech_power_built` and `bat_tech_energy_built` hold CUM-3, for the day's (or TSAM period's) charge, discharge and SOC bounds (charge power = discharge power for a battery technology), the reserve headroom, the firm capacity (CAP-5) and the reported `cumulative_bat_tech_power` / `cumulative_bat_tech_capacity`; Benders' copies and cut gradients degrade each build the same way. The dispatch receives these degraded MW and MWh with no further degradation (perfect foresight), or, in a later myopic year, the build as an existing battery of its age with the technology's rate, which CUM-2 and the dispatch degrade alike. The fixed O&M stays on the rated power built (OBJ-3c). Earlier versions never degraded what the master built, in the master or in the dispatch, so a battery technology's `degradation_rate` had no effect.

### 6.4 Transmission Cumulative Capacity


\[
\bar{F}^{cum}_{y,\ell} = \bar{F}_{\ell} + \sigma_\ell \sum_{y' \in \mathcal{Y}^{inv},\, y' \leq y} I^{tr}_{y',\{i(\ell),j(\ell)\}} \tag{CUM-4}
\]

The corridor has one investment variable, and the lines of the corridor split it: \(\sigma_\ell\) is the line's capacity over the capacity of the corridor's lines, an equal share when they have none (two candidate lines of 0 MW). A transformer beside a line receives nothing; on a pair of buses joined by transformers only, they split the investment by rating. Two parallel lines therefore gain together what the corridor pays for, as in the dispatch. Transmission investment does not retire.

### 6.5 Capacity State Variables


The sums above do not enter the hourly constraints directly. For each year \(y\), each built capacity (candidate technology, battery-technology power and energy per site, expandable corridor, reservoir, converter, fuel storage, route transport and electrolyzer) has a state variable defined by one equality, e.g. for a technology:

\[
C^{tech}_{y,k,n} = \sum_{\substack{y' \in \mathcal{Y}^{inv},\, y' \leq y \\ y - y' < \tau_{k,n}}} (1 - \delta_{k,n})^{y-y'} \, I^{tech}_{y',k,n}, \qquad C^{tech}_{y,k,n} \geq 0 \tag{CUM-5}
\]

(`cap_tech_y*_t*_b*`, defined by `def_cap_tech_y*_t*_b*`; likewise `cap_bt_pow_*`, `cap_bt_en_*`, `cap_trans_*`, `cap_res_*`, `cap_conv_*` and `cap_fuel_*`). Every representative-day or TSAM-period constraint limited by a built capacity uses \(C_{y,\cdot}\): output and offer-curve segments, reserve headroom, curtailment, battery power and energy, line flows, reservoir levels, converters, fuel tanks, routes and electrolyzers.

The LP and its optimum are the same as with the sums written out. Only the size changes. With the sums, each investment variable appeared in every hourly row of every later year. A 25-year master with 136 nodes had about 13,000 such dense columns, and its interior-point factorisation was too large to solve. Now an investment variable appears only in its CUM-5 definitions (at most one per year), the yearly rows (investment limits, budget, adequacy) and the objective, so its column length does not depend on the number of hours modelled. The objective's fixed O&M and the adequacy constraint keep the sums. The Benders master has no hourly rows and no state variables. Results are extracted from the investment variables as before.

---


## 7. Constraint Families

### 7.1 Investment Limits (TECH)


**Julia function**: `add_investment_constraints!(model, vars, input)`

**TECH-1: Technology investment limit** (`cumul_tech_t*_b*`). The MW built and still in service is at most the limit; a build retires at age \(\tau_{k,n}\) (CUM-1b) and frees its room, as GenX's `Max_Cap_MW` and PyPSA-Eur's `p_nom_max`:

\[
\sum_{\substack{y' \in \mathcal{Y}^{inv},\, y' \leq y \\ y - y' < \tau_{k,n}}} I^{tech}_{y',k,n} \leq \bar{I}_{k,n} \qquad \forall\, y \in \mathcal{Y}^{inv},\; k,\; n : \bar{I}_{k,n} > 0 \tag{TECH-1}
\]

A row whose builds all lie in the next row's is left out (`in_service_build_sets`, `add_in_service_limit!`), so without a retirement in the horizon there is one row, over every build; the rows of earlier years are named `…_y{y}`. Earlier versions summed every build of the horizon, retired or not, so a site whose build retired could not be built again.

**TECH-2: Battery-technology limits** (`cumul_bat_tech_pow_*`, `cumul_bat_tech_cap_*`), on the power and the energy in service in the same way, with the battery technology's lifetime:

\[
\sum_{\substack{y' \leq y \\ y - y' < \tau_{k,n}}} I^{bat,P}_{y',k,n} \leq \bar{I}^{P}_{k,n}, \qquad \sum_{\substack{y' \leq y \\ y - y' < \tau_{k,n}}} I^{bat,E}_{y',k,n} \leq \bar{I}^{E}_{k,n} \qquad \forall\, y \in \mathcal{Y}^{inv} \tag{TECH-2}
\]

**TECH-3: Battery-technology duration**, applied to each period's investment (`bat_tech_min_dur_*`, `bat_tech_max_dur_*`):

\[
h^{min}_{k} \, I^{bat,P}_{y,k,n} \leq I^{bat,E}_{y,k,n} \leq h^{max}_{k} \, I^{bat,P}_{y,k,n} \qquad \forall\, y \in \mathcal{Y}^{inv},\, k,\, n \tag{TECH-3}
\]

TECH-1 to TECH-3 hold per site, on the node's limit (`cumul_tech_t{k}_n{n}`, `cumul_bat_tech_pow_bt{k}_n{n}`, `cumul_bat_tech_cap_bt{k}_n{n}`, `bat_tech_min_dur_bt{k}_n{n}_y{y}`). Earlier versions limited each bus at the node's value and added a cap on the node's sum (TECH-4, `cumul_node_*`); with one decision per node (§3.1) the node's limit is the only one.

**TECH-5: Reservoirs and converters** do not retire: each has a cap on the sum of its builds (`cumul_res_g*_b*`; `cumul_conv_*`).

**TECH-6: Transmission limit** (`cumul_trans_{i}_{j}`, `cumul_trans_nodes_{m}_{n}`). `transference_invest_max` limits what two nodes gain between them, however many pairs of buses join them (lines at several voltages). Lines do not retire, so what the corridors \(\mathcal{C}_{mn}\) between nodes \(m\) and \(n\) gain over the horizon is at most their room \(\bar{I}^{tr}_{mn}\): the smallest, over the ends \(e\) that take part in the limit (§7.3), of the end's `transference_invest_max`, less \(B_{mn}\), what earlier years of a myopic run built between the two nodes (`transfer_built`, `corridor_invest_room`):

\[
\sum_{y \in \mathcal{Y}^{inv}} \sum_{(i,j) \in \mathcal{C}_{mn}} I^{tr}_{y,i,j} \leq \bar{I}^{tr}_{mn} = \max\left(\min_{e} \bar{I}^{tr}_e - B_{mn},\, 0\right) \tag{TECH-6}
\]

Each period's variable keeps the same bound. Two buses of one node joined by transformers have the limit for themselves. Earlier versions bounded only each period's investment, so a corridor could gain the limit in every year of the horizon.

### 7.2 Budget Constraint (BUD)


**Julia function**: `add_budget_constraints!(model, vars, input; operating)`

The budget \(\bar{B}\) is the system's `max_annual_investment` (\$/yr; files may still call it `max_annual_system_cost`). For each investment-period start year, the overnight cost of that year's builds must not exceed it (with slack, priced at \(\pi^{bud}\) in OBJ-7), `budget_y{y}`. With `max_annual_investment: null` there is no budget: neither the row nor its slack is built (`has_budget`), as PyPSA builds a global constraint only when one is given.

\[
\sum_{k,n} c^{inv}_{k,n} I^{tech}_{y,k,n} + \sum_{k,n} \left( c^{inv,P}_{k,n} I^{bat,P}_{y,k,n} + c^{inv,E}_{k,n} I^{bat,E}_{y,k,n} \right) + \sum_{\{i,j\}} \max(c^{tr}_i, c^{tr}_j) I^{tr}_{y,\{i,j\}} + \sum_{g,n} c^{res}_{g,n} I^{res}_{y,g,n} \leq \bar{B} + s^{bud}_y \tag{BUD-1}
\]

The budget limits the capital spent in the year, not the annuities of OBJ-2, and without the interest of LT-3. A build with a construction time counts in each year it is paid in (LT-2): \(c^{inv}_{k,n} I^{tech}_{y,k,n} / \Lambda_k\) in the rows of the years \(\mathcal{O}_k(y)\) instead of all of it in row \(y\), and the same for corridors and reservoirs. With investment periods of several years, a construction year that is not a period start has its own row, with that spending. In a myopic run the construction years are already planned: LT-4. Converters and primary-energy investment are not part of it.

With `budget_scope: total` the same row also holds the money the year spends on operation (`budget_operating_cost`): \(S^{op}_y\), what the representative days or TSAM periods pay, scaled to the year like their cost (`day_operating_spend`, `year_day_spend`), plus the year's asset costs \(C^{asset}_y\) (`build_annual_asset_cost`: fixed O&M, life extension and decommissioning, which are payments of the year too):

\[
\text{(left side of BUD-1)} + S^{op}_y + C^{asset}_y \leq \bar{B} + s^{bud}_y \tag{BUD-2}
\]

\(S^{op}_y\) counts the categories of the dispatch's operating budget (COST-1): the fuel (or offer-curve segments) and maintenance of existing generators and candidate technologies, the maintenance of batteries and battery technologies, start-ups, converter and line-flow costs and, with primary energy, the fuel bought and transported and the electrolyzers' cost. It leaves out every modelling penalty (unserved energy at VOLL, reserve, inertia and N-1 shortfalls, curtailment cost, RE-target shortfall and growth cap, SOC and spillage penalties, fuel shortfall and excess, slacks), battery throughput degradation, and the CO2 price and CO2-budget violations: a carbon price is a transfer to the state, not a cost of operating the system.

One row per budget year, with the same slack and price. A build that lowers the year's fuel bill by more than its overnight cost then makes room in the budget, and one that does not uses it up. In a stochastic master the row holds the scenarios' operating costs weighted by their probabilities (each with its own multipliers). The default, `budget_scope: investment`, is BUD-1 alone. The Benders master has no operating cost: with `total`, the run solves the monolithic master instead (with a warning). With `total` the budget also reaches the year's dispatch, whose operating budget is what the capital of the row (BUD-1's left side, kept as `budget_investment`) leaves of \(\bar{B}\), at the same price \(\pi^{bud}\) per \$ above it ([COST-1](operational-dispatch.md#annual-operating-budget)); the dispatch's own operating budget, `max_annual_operating_cost`, rules instead where it is set.

The model writes BUD-1 and BUD-2 in M\$ (`BUDGET_ROW_UNIT`): every cost and \(\bar{B}\) divided by \(10^6\), the slack \(s^{bud}_y\) in M\$ at \(10^6 \pi^{bud}\) per M\$. With `budget_scope: total` the year's operating money is its own variable, `budget_op_y{y}` (M\$), defined by the row of that name, and BUD-2 holds that one variable instead of every day variable that spends:

\[
\beta^{op}_y = \frac{S^{op}_y + C^{asset}_y}{10^6} \tag{BUD-2a}
\]

The feasible set and the optimum are those of the rows in \$. Written in \$, one row held the overnight cost of a build (up to about \(10^7\) \$/MW) next to tens of thousands of day terms (about 1 \$ per MWh) against a budget of about \(10^9\) \$, and with RE-3b in MWh (§7.5) HiGHS's interior point (HiPO) stalled. On a three-year master of 136 buses (5 representative and 3 critical days, a budget of 3.2 G\$ with `budget_scope: total` and a 10 % growth cap) HiPO stopped and HiGHS finished with IPX in 1,094 s. With the rows in M\$ and GWh HiPO converges by itself in 84 iterations (264 s), to the same optimum (difference below \(10^{-10}\)) and the same duals. Reports give the slack in \$ and the dual in \$/\$.

### 7.3 Transmission Corridors


**Julia function**: `corridor_invest_room(input, corridors, i, j)`

Transmission investment exists only on corridors that have a line or transformer between buses \(i\) and \(j\), possibly a candidate line of 0 MW such as a development zone's interconnection. A corridor has one investment variable, \(I^{tr}_{y,i,j}\) with \(i < j\), as a line has one capacity: what is built serves both directions of flow. An end of the corridor takes part in its limit where the corridor already has capacity or where that end's bus allows investment (`transference_invest_max > 0`); a candidate from a development zone takes its limit from the zone's end only. The corridor's room is that of its two nodes (TECH-6), the smallest limit of the ends that take part, and the variable is created only where it can be non-zero: a line without room at one of its ends has none. Capacity bought between buses with no line or transformer could not reach the dispatch, so it is not offered. A line of 0 MW base capacity carries flow once capacity is built on it.

A corridor that an inter-system link joins has a limit and a cost of its own (`corridor_invest`): \(\bar{I}^{tr}_{mn}\) is the link's `max_investment_MW`, less what earlier years of a myopic run built, and its cost is the link's `investment_cost_per_MW`. The two nodes' `transference_invest_*` do not enter, and the link's values do not reach the nodes' other corridors. See [Inter-System Links](dc-power-flow.md#inter-system-links).

Every bus takes the `transference_invest_max` and `transference_invest_cost` of its node, so two buses of one node joined by a transformer are a corridor too. What is built on a pair joined by transformers only raises their limit, is charged at the buses' `transference_invest_cost` per MW like a line, and reaches the dispatch as `rated_power_mva` of the transformers (1 MVA per MW, split by rating). Leave `transference_invest_max` at 0 on a node whose transformers must keep their rating.

A line's capacity in year \(y\) is its base capacity plus its share \(\sigma_\ell\) of the cumulative investment on its corridor (CUM-4). The dispatch receives each corridor's investment split among its lines the same way.

Each corridor without a cost of its own is charged once, at the higher of its two ends' `transference_invest_cost` per MW, \(\max(c_i, c_j)\). An end left at 0 (the default) does not make the line cheaper. A development zone's interconnection therefore costs the larger of the zone's interconnection cost and the connection node's `transference_invest_cost`.

### 7.4 Capacity Adequacy (CAP)


**Julia function**: `add_capacity_adequacy_constraints!(model, vars, input)`

The system's `planning_reserve` switches this rule (off by default). Off, the master has none of the rows and variables of this section: no CAP row, no shortfall \(s^{cap}_{y,n}\) and no import variable. The capacity then follows from the power balance of the representative and critical days and the value of lost load.

Firm generation and storage capacity, plus net imports at the peak, must meet peak demand with a reserve margin at each node:

\[
\sum_{n' \in n} \Big[ \sum_g \alpha^{cc}_{g,n'} \bar{P}^{cum}_{y,g,n'} + \sum_k \alpha^{cc}_{k,n'} \bar{P}^{tech}_{y,k,n'} + \sum_b \alpha^{cc}_{b,n'} \beta_{b,n'} \bar{P}^{bat,cum}_{y,b,n'} + \sum_k \alpha^{cc}_{k,n'} F^{bt}_{y,k,n'} \Big] + \sum_{m} \left( f^{cap}_{y,m \to n} - f^{cap}_{y,n \to m} \right) + s^{cap}_{y,n} \geq D^{peak}_{y,n} \cdot M_{res} \qquad \forall\, y,\; \text{node } n \tag{CAP-1}
\]

\[
0 \leq f^{cap}_{y,m \to n} \leq \sum_{i \in m,\, j \in n} \left( C_{ij} + \sum_{y' \leq y} I^{tr}_{y',i,j} \right) \tag{CAP-3}
\]

\(f^{cap}_{y,m \to n}\) (`cap_import_y…`) is the peak-hour transfer from node \(m\) to node \(n\), bounded by the capacity \(C_{ij}\) of the existing branches between their buses plus the cumulative transfer investment. \(C_{ij}\) is the sum of the branches the master's days use between the two buses (`corridor_capacities`): the lines, or the links of the adjacency matrix when there is no line data, and the transformers. A node can therefore rely on a neighbour's surplus instead of building locally; nodal peaks are treated as coincident, which is conservative, and line losses are ignored.

where the peak demand at node \(n\) in year \(y\) is:

\[
D^{peak}_{y,n} = \max_{t \in y} \left[ D_{t,n} \right] \tag{CAP-2}
\]

The constraint (`cap_adequacy_y{y}_node{n}`) is per node and sums over the node's buses. Each unit counts at its firm share \(\alpha^{cc}\) (`firm_capacity_credit`), which depends on its kind:

- **Variable renewables** (`is_variable_renewable`: a `Renewable` unit on sun, wind, an ocean resource, no fuel, or water without a reservoir): their capacity credit, the minimum of their availability profile, so solar counts as 0.
- **Every other generator, technology and storage unit** (thermal, biomass, geothermal, reservoir hydro, batteries): their mean availability \(a\) over the node's peak period \(T^{peak}_{y,n}\), the year's time steps in the top 10 % of the node's demand (at or above its 90th percentile), so the derates, outages and seasons in the profile count: a sugar mill idle in the peak season counts as 0, a unit derated to 80 % at the peak as 0.8, a unit out on a scheduled outage over the whole peak period as 0.

\[
\alpha^{cc}_{g,n'} = \frac{1}{|T^{peak}_{y,n}|} \sum_{t \in T^{peak}_{y,n}} a_{g,n',t} \qquad \text{(dispatchable units and storage)} \tag{CAP-4}
\]

**Storage counts up to its energy** (CAP-5). A battery counts at most the power its usable energy sustains over the critical period of \(H^{firm}\) hours, min(power, usable energy / \(H^{firm}\)). For an existing or life-extended battery, whose energy-to-power ratio is fixed (degradation shrinks both alike),

\[
\beta_{b,n} = \min\Big(1,\; \frac{\eta^{u}_{b,n} \, E_{b,n}}{P_{b,n} \, H^{firm}}\Big), \qquad \eta^{u}_{b,n} = (\text{SOC}^{max}_{b,n} - \text{SOC}^{min}_{b,n}) \, \eta^{dis}_{b,n} \tag{CAP-5}
\]

(`usable_energy_ratio`; \(E\) MWh, \(P\) MW of discharge). For a battery technology the firm power is a variable per site (`bat_tech_firm_y{y}_bt{k}_n{n}`) bounded by the power and the usable energy built and in service that year (`bat_tech_power_built`, `bat_tech_energy_built`):

\[
0 \leq F^{bt}_{y,k,n} \leq \bar{P}^{bt}_{y,k,n}, \qquad H^{firm} F^{bt}_{y,k,n} \leq \eta^{u}_{k,n} \, \bar{E}^{bt}_{y,k,n} \tag{CAP-5b}
\]

(`bat_tech_firm_power_…`, `bat_tech_firm_energy_…`; one per site of the technology). Both are linear. \(H^{firm}\) is `master_problem.storage_firm_hours`, or by default derived from the data (`critical_day_plan`, `master_storage_firm_hours`): the longest stretch of a critical day (§8.1b) without solar, i.e. the steps where the solar profiles (those at most 1 % of their peak at the same step of the day on at least 90 % of days), weighted by the capacity behind them, give at most 1 % of their peak, read cyclically through the day; without a solar profile, the longest stretch whose renewable supply index stays below the relative demand; 4 h without renewable profiles; between one step and 24 h. Earlier versions counted every battery at its full power whatever its duration, so a 4-hour battery covered a 13-hour low-renewable night on paper and the dispatch shed load at night.

A unit without an availability profile counts fully. The availability \(a\) includes the unit's risk coefficient \(\kappa^{risk}\) (`risk_coefficient`, default 1; see [Risk & Resilience](risk-resilience.md)), which this rule therefore does not apply again. Earlier versions counted every non-`Renewable` unit and all storage fully whatever their availability, and `Renewable` dispatchable units (biomass, reservoir hydro) at the minimum of their profile (0 for a seasonal mill). Life-extended capacity counts at its firm share, like the unit it extends. \(D^{peak}_{y,n}\) is the maximum of the node's demand over the year's time steps.

### 7.5 RE Target Constraints (RE)


**Julia functions**: `calculate_target_ratios(input)`, `add_re_target_constraints!()`, `add_re_growth_cap!()`, `define_re_share!()`

RE targets are set per system \(\sigma\) (one global system when the configuration has a single system).

The **RE share** is one quantity everywhere in ESFEX (these targets and bounds, the Benders, stochastic and MGA masters, the myopic anchors, the dispatch's target and results, the HDF5 file and the dashboard): renewable generation over total generation, energy-weighted over the year,

\[
\text{RE share}_{\sigma,y} = \frac{E^{RE}_{\sigma,y}}{G_{\sigma,y} + I_{\sigma,y}},
\]

with renewable meaning a generator or technology of type `Renewable` (`is_renewable_unit`) and \(G_{\sigma,y}\) the output of all of them. \(I_{\sigma,y}\) is what the system takes from the other systems of the run less what it sends them, 0 for a system on its own, whose share is then at most 1: renewable energy counts where it is generated and trade alone does not move the share, as in the renewable share of electricity Eurostat reports (gross generation plus imports less exports). A system that exports more than its fossil generation passes 100 %, and one that imports more than it exports stays below. Over all the systems \(\sum_\sigma I_{\sigma,y} = 0\). Earlier versions left \(I\) out, so importing relaxed a system\'s target, whatever the import was made from. Battery discharge is neither (a battery may charge from fossil units). 100 % means no fossil generation; total generation includes the energy later lost in lines and storage, so a 100 % target asks for no fossil generation at all. Earlier versions measured the master's share on demand (renewable energy used over demand), which passed 100 % while fossil units still ran (102–105 % in one case), and the dispatch's annual share was the unweighted mean of its windows' shares.

**RE-1: The years with a target.** The configuration declares a share \(\rho^{target}_{\sigma,y}\) for the calendar years \(\mathcal{Y}^{re}_\sigma\) it names (`target_re_penetration_by_year`) or, when it names none, for the last planned year \(Y\) (`target_re_penetration`). Under perfect foresight only those years are asked for it, and the plan chooses the shares of the others knowing the targets ahead:

\[
\rho^{ask}_{\sigma,y} = \begin{cases} \min\!\big(\rho^{target}_{\sigma,y},\; \rho^{init}_\sigma + y\,\Delta\rho^{max},\; 1\big) & y \in \mathcal{Y}^{re}_\sigma \\ 0 & \text{otherwise} \end{cases} \tag{RE-1}
\]

A target is never above what the largest yearly step reaches from the initial share. The initial penetration \(\rho^{init}_\sigma\) is year 0, the share before the first year's builds, as the floor and the growth cap of RE-3 count it: the usable energy of the existing renewables the first year has in service (their power at their age, none of a unit past its `life_time` or not yet in service, life-extended units left out as in the allowance of RE-3) over the first year's demand. Usable is, each hour, what the renewables of the system have available together, up to the demand of the whole system: the network takes a node's surplus to the others, and only what passes the demand of them all is lost. A unit with a reservoir has the energy of its water in the year (its inflow and what the reservoirs above it release, × its turbine efficiency), up to its power. In a merged run each system counts against its own demand. A declared year outside the plan is not asked for.

**RE-1m: Myopic planning.** A one-year master does not see the targets ahead, so each takes its year's target (`re_target_override`) from the straight lines that join the initial share in year 0 and the declared targets. Between two of them, in years \(y_a < y_b\) with shares \(\rho_a\) and \(\rho_b\):

\[
\rho^{line}_{\sigma,y} = \rho_a + \frac{y - y_a}{y_b - y_a}\,(\rho_b - \rho_a) \quad (y_a < y \leq y_b) \tag{RE-1m}
\]

with the step from the previous year's target (year 0's for year 1) clamped to \([\Delta\rho^{min}, \Delta\rho^{max}]\), and the target never above the highest one declared, \(\bar\rho_\sigma\) of RE-3a (the minimum step would otherwise push the path past it). A declared year after the last planned one still sets the line the plan's years follow; after the last declared year nothing is asked. RE-3 has the bounds of a myopic year (below).

Earlier versions asked for the straight line in every year under perfect foresight too, a yearly policy no configuration had declared. In a 26-year plan of a 136-node case with a 100 % target in the last year, a shortfall priced at the value of lost load and five modelled days a year, the line made the objective 6.4 % higher than the target in the last year alone, most of it the penalties of early years' shortfalls and of load shed for lack of budget, for 2.6 % less fossil generation over the horizon.

Without a target and without a minimum increment (\(\rho^{target} = 0\), \(\Delta\rho^{min} = 0\)) nothing is asked of the share in any year. RE-2 is not built in a year that asks nothing. RE-2 is one row per system and year over every generation variable of the year, so a row that asks nothing is left out, as a policy that is switched off.

**RE-2: RE target** (annual, soft, `re_target_s{σ}_y{y}`). The renewable generation of system \(\sigma\) over the year, from its representative days (or TSAM periods) scaled to the year as their cost is, plus the energy missing, covers the required share of its total generation and net imports scaled the same way: the year's target (RE-1, RE-1m) or, with a minimum increment, the floor \(F_{\sigma,y}\) of RE-3, whichever is higher:

\[
E^{RE}_{\sigma,y} + s^{re}_{\sigma,y} \geq \max\!\big(\rho^{ask}_{\sigma,y},\, F_{\sigma,y}\big) \, \big(G_{\sigma,y} + I_{\sigma,y}\big) \tag{RE-2}
\]

\[
E^{RE}_{\sigma,y} = \sum_{d} w_d \sum_{t} \Big( \sum_{g \in \mathcal{G}_{RE}} \sum_{n \in \sigma} P^{day}_{g,n,t} + \sum_{k \in \mathcal{K}_{RE}} \sum_{n \in \sigma} P^{tech}_{k,n,t} \Big), \qquad G_{\sigma,y}: \text{ the same over all } g \in \mathcal{G},\ k \in \mathcal{K}, \qquad D_{\sigma,y} = \sum_d w_d \sum_t \sum_{n \in \sigma} D_{n,t}
\]

with \(w_d = \Delta t \, \omega_d\) for a representative or critical day (\(\omega_d = (H_{year}/24)/D_r\) without critical days) and \(\Delta t \, w_p\) for a TSAM period, and \(D_{n,t}\) a bus's share (`demand_fraction`) of its node's demand with the year's growth (`system_day_renewable`, `system_day_generation`, `system_day_demand`). \(I_{\sigma,y} = \sum_d w_d \sum_t \big( \sum_{\ell \in \text{into } \sigma} f_{\ell,t} - \sum_{\ell \in \text{out of } \sigma} f_{\ell,t} \big)\) over the branches that join \(\sigma\) to another system (`system_net_imports`), with the flow in the middle of the branch: each system bears the loss at its own end. Battery discharge does not count, as in the dispatch. RE-2 is linear: the target is data. The shortfall \(s^{re}_{\sigma,y}\) (MWh/year) is charged at \(c^{fre}\) in the year's operating cost and discounted like it; in a stochastic master each scenario has its own shortfall, priced with its `penalty_fre_penetration` multiplier and weighted by its probability. The target is a planning target: a day rich in sun or wind may make up for a poor one, as over a dispatch window. Each system of a merged run has its own target and its own slack. Earlier versions held the target on every representative day (its shortfall at the same \(c^{fre}\) per MWh), so a day's surplus could not make up for another's, plus a yearly ratio with a fraction-valued slack that never bound.

**RE-2b: Renewable generation over demand** (`re_energy_ratio[(σ,y)]`). \(\rho_{\sigma,y}\) is the share the growth cap is measured on (RE-3b): it carries a year's renewable generation (after curtailment) to the next year's cap and, in Benders, from the subproblems of one year to those of the next (BEN-RE):

\[
\rho_{\sigma,y} = E^{RE}_{\sigma,y} / D_{\sigma,y} \tag{RE-2b}
\]

In a master with representative days or TSAM periods \(\rho_{\sigma,y}\) is this expression of the day variables, not a variable with a defining row: the row \(\rho_{\sigma,y} D_{\sigma,y} = E^{RE}_{\sigma,y}\) put the year's demand (MWh, about \(2 \times 10^7\) in one case) in the matrix next to the day weights, the widest coefficient range of the master. In the Benders master, which has no days, it is a variable.

It is not the RE share of RE-2 (that is \(E^{RE}/(G + I)\), a ratio of two decisions) and has no upper bound. In a stochastic master it is the probability-weighted generation over the weighted demand. The reported share (`re_penetration_by_year`, §12) is the achieved \(E^{RE}/(G + I)\), probability-weighted in a stochastic master; \(\rho\) itself is reported as `re_demand_share_by_system`.

**RE-3: RE increment bounds.** The minimum increment sets a floor that the share must reach or pay the shortfall of RE-2 for, a straight line from the initial share (clamped to \([0, 1]\)) that stops at \(\bar\rho_\sigma\), the highest share the system declares for the first planned year or later, or at 100 % when it declares none:

\[
F_{\sigma,y} = \min\!\big(\rho^{init}_\sigma + y\,\Delta\rho^{min},\; \bar\rho_\sigma\big), \qquad \bar\rho_\sigma = \max_{y'} \rho^{target}_{\sigma,y'} \;\text{ or }\; 1 \tag{RE-3a}
\]

A minimum increment leads to a target; it does not ask for more. Earlier versions stopped it only at 100 %: from 28 % to a target of 30 % in 26 years, the default point a year asked for 54 % in the last one.

The maximum increment caps the growth of the **actual** renewable generation, as a share of demand \(\rho_{\sigma,y}\) (RE-2b), over the previous year's (`re_max_increment_s{σ}_y{y}`), year 1 over the initial share \(\rho^{0}_\sigma\) (clamped to \([0, 1]\)):

\[
E^{RE}_{\sigma,1} \leq \big(\rho^{0}_\sigma + \Delta\rho^{max}\big)\, D_{\sigma,1} + s^{grow}_{\sigma,1}, \qquad
E^{RE}_{\sigma,y} \leq \frac{D_{\sigma,y}}{D_{\sigma,y-1}}\, E^{RE}_{\sigma,y-1} + \Delta\rho^{max}\, D_{\sigma,y} + s^{grow}_{\sigma,y} \quad (y \geq 2) \tag{RE-3b}
\]

(`re_cap_prev_allowance`), that is \(\rho_{\sigma,y} \leq \rho_{\sigma,y-1} + \Delta\rho^{max}\). The demand is data, so every year is exact and both bounds are linear. The initial share is usable renewable energy over demand as well, and a myopic year's anchor is the \(\rho\) the year before achieved. The cap is measured on demand, as GenX's energy share requirement and the renewable shares of PyPSA-Earth and Switch are: earlier versions measured it on total generation \(G\), which the model decides, and energy lost in the lines raised the cap, so the master lost energy it did not need to wherever the cap bound (on a one-year master with line losses, 3,492 of the 4,249 MW·step the lines lost were beyond their flows' losses, repaired by a second solve). The RE target of RE-2 stays on total generation: at 100 % no fossil unit runs, even to cover the losses. A system with a 5 % share and \(\Delta\rho^{max} = 0.10\) reaches at most 15 % in year 1 and 25 % in year 2, however cheap new renewables are; a year that grows less (a dark year, or a held-back build) lowers the next year's cap with it. Renewable energy above the cap is **curtailed**: it does not count toward the share and pays `curtailment_cost` per MWh, like any curtailment. Curtailing the existing variable renewables down to the cap is exempt from the curtailment limit `max_curtailment_ratio` (RE-3c), so a year whose existing units alone would pass the cap curtails the excess instead of paying for it at the value of lost load. Building renewables above the cap still does not pay, since their energy would be lost: the exemption covers only the existing units. The slack \(s^{grow}_{\sigma,y}\) (MWh/year, `slack_re_cap_s{σ}_y{y}`) is a last resort, priced at `re_cap_penalty` (the value of lost load \(c^{VOLL}\), at least \(c^{fre}\)) in the year's operating cost, for renewable output that cannot be curtailed (a reservoir's minimum release, say); `diagnose_infeasibility` reports it as `re_max_increment_s{σ}_y{y}`.

The model writes RE-3b in GWh (`RE_CAP_ROW_UNIT`): the demand terms divided by \(10^3\), the slack in GWh at \(10^3\) `re_cap_penalty` per GWh. The year's renewable generation is its own variable, `re_cap_energy_s{σ}_y{y}` (GWh), defined by the row of that name. RE-3b of year \(y\) holds that variable and the one of year \(y-1\) instead of two years' day variables:

\[
\varepsilon_{\sigma,y} = \frac{E^{RE}_{\sigma,y}}{10^3} \tag{RE-3d}
\]

The feasible set and the optimum are those of the rows in MWh, where the right side reached about \(3 \times 10^6\) MWh (see §7.2 for what the rows in MWh and \$ did to HiGHS's interior point). Reports give the slack in MWh and the dual in \$/MWh.

**RE-3c: curtailment the cap forces** (`re_cap_exemption`, `re_cap_exempt_energy`). With \(A_{\sigma,y}\) the energy the existing variable renewables of system \(\sigma\) can produce over the year's representative days, scaled to the year (power in service within their lifetime × availability; life-extended units and candidates do not count), \(D_{\sigma,y}\) its demand scaled the same way and \(\hat{k}_{\sigma,y}\) the cap's share (the previous year's share plus \(\Delta\rho^{max}\), at most 1), the system may curtail beyond the limit the share

\[
\theta_{\sigma,y} = \max\Big(0,\; 1 - \frac{(1 + \bar{\kappa})\, \hat{k}_{\sigma,y} D_{\sigma,y}}{A_{\sigma,y}}\Big) \tag{RE-3c}
\]

of the year's available existing energy (\(D\) is the cap's base): \(\theta_{\sigma,y} A_{\sigma,y}\) is added to the right side of the year's curtailment limit CURT-1. Then the existing units can be held at the cap with the year's other curtailment within \(\bar{\kappa}\). \(\theta\) is a constant computed from the data: \(\hat{k}\) uses the initial share \(\rho^0_\sigma\) in year 1 (a myopic year: the share the year before achieved, exact) and later the higher of the year before's required share (RE-2) and the least share its existing renewables left it, \(\min(A/((1+\bar{\kappa})D), \hat{k})\). \(\theta = 0\) in every year whose existing renewables stay under that cap, and without a cap or curtailment limit. Earlier versions priced this excess at the value of lost load: a myopic run paid 8.3–10.9 G\$ in three years for some 1.2 TWh above the cap. Each bound is added only when it is active (\(\Delta\rho^{min} > 0\), \(\Delta\rho^{max} < 1\)). A minimum increment above the maximum is not infeasible either: the floor's shortfall is paid. In a stochastic master each scenario caps its own share over its own previous year, as its target is its own.

Earlier versions bounded the increments of a *credited* share \(\rho_{\sigma,y} D_{\sigma,y} \leq E^{RE}_{\sigma,y} + s^{re}_{\sigma,y}\) that the master could set as low as it liked, so \(\Delta\rho^{max}\) never limited the renewable energy: a myopic master went from a 5 % share to 89 % in its first year.

In myopic planning, the target of a year (RE-1m) is never below the floor \(F_{\sigma,y}\) perfect foresight places on it; the share reached in earlier years moves neither. The cap RE-3b of year \(k\) is measured from the renewable share of demand the year before achieved, clamped to \([0, 1]\) (`re_share_anchor`, from `re_demand_share_by_system`; year 0: the initial share). In Benders the same bounds are in each year's subproblem, the cap measured from the master's share of the year before ([§11b](#11b-benders-decomposition)).

The dispatch of the planned years holds the cap too, each year measured from the renewable share of demand its own year before reached ([RE-2](operational-dispatch.md#re-2-growth-cap-of-the-renewable-share)). The master sees the year through its representative and critical days; the dispatch runs every hour, and where it could use more of the fleet's renewable energy than the plan counted, the year's share would grow by more than \(\Delta\rho^{max}\).

### 7.6 Retirement and Life Extension (RET)


**Julia function**: `add_retirement_cascade_constraints!()`

**RET-1: Age-based retirement.** An existing unit contributes its degraded capacity while \(0 \leq a^0 + y - 1 < \tau\); an investment made in year \(y'\) contributes while \(y - y' < \tau\). These conditions are evaluated at model construction time.

**RET-2: Life-extension cascade.** Past its lifetime a unit contributes only \(X_{y,g,n}\) (CUM-1), which can only decrease over time, so a retired MW cannot come back (`cascade_gen_g*_n*_y*`, `cascade_bat_b*_n*_y*`):

\[
X_{y,g,n} \leq X_{y-1,g,n}, \qquad X^{bat}_{y,b,n} \leq X^{bat}_{y-1,b,n} \qquad \forall\, y \geq 2 \tag{RET-2}
\]

---


## 8. Representative Day Validation


Representative day subproblems link strategic investment decisions to operational feasibility. Without them, the Master Problem could select investments that are infeasible in practice.

### 8.1 Representative Day Selection


**Julia functions**: `representative_day_offsets(demand, num_years, num_days, min_separation, timesteps_per_day, timesteps_per_year; profiles)`, `select_matching_days(...)`, `representative_day_ratios(...)`, `master_rep_days(input, y_idx)`

The days are chosen **once for the whole horizon** and every year models the same calendar days, each with its own demand and its own block of multi-year profiles. The selection runs on the horizon-mean demand and the horizon-mean renewable availability (the mean over the planning years of each step of the year). It keeps the peak day and picks the other days so that the year they stand for has the real year's demand and renewable energy:

1. Daily means of each feature \(f\) on each day \(d\) of the mean year, \(x_{d,f}\): the system demand \(\sum_n \bar{D}_{d,t,n}\), and every distinct renewable availability profile (existing renewable generators and renewable candidate technologies, each averaged over the nodes where its units have rated power or may be built). \(\bar{x}_f = \frac{1}{365}\sum_d x_{d,f}\) is the annual mean.
2. Select the global peak day first: \(\arg\max_d \max_t \sum_n \bar{D}_{d,t,n}\).
3. Divide the year into \(D_r\) segments for seasonal diversity; every segment but the peak day's gets one day, \(\geq\) `min_day_separation` days from every other selected day (a segment with no valid day takes one from anywhere in the year).
4. Choose those days to minimise

\[
\sum_f \Big( \frac{1}{|\mathcal{D}|} \sum_{d \in \mathcal{D}} \frac{x_{d,f}}{\bar{x}_f} - 1 \Big)^2 \tag{RD-1}
\]

greedily one segment at a time, then by moving one day, or two days together, within their segments while RD-1 decreases. Ties go to the higher-peak day.

Every day has the same weight \(\Delta t \cdot H_{year} / (24 D_r)\) (OBJ-4), so RD-1 at 0 means that the demand energy, and the energy per MW of each renewable profile, that the master sees equal the year's. The runner logs, per feature, the mean on the days over the annual mean ("Representative days mean / annual mean: demand 1.002, …", `representative_day_ratios`) and warns when one is off by more than 10 %. With few days a strongly seasonal profile cannot be matched exactly: one that is zero for two thirds of the year is either on 1 of 5 days (0.6 ×) or on 2 (1.2 ×).

The runner chooses the days (`master_rep_day_offsets` in the bridge) and passes them to every master of the run as `rep_day_offsets` (steps within a year): the perfect-foresight, stochastic, MGA and Benders masters and each annual master of a myopic run. The log lists their dates ("Representative days, the same for every planning year: …"). A master built without them (the Julia API) chooses them the same way from its own `base_demand` and the availability of its renewable generators and technologies (`master_re_profiles`). Earlier versions chose each year's own peak days, so the weather sample changed from year to year: in one myopic run the share the existing renewables gave swung 49 → 59 → 54 → 67 % with no capacity change, and years pushed over the growth cap (RE-3b) paid for it at the value of lost load. They also took the highest-peak day of each segment from the demand alone: where hot days are sunny and windy, the master saw a year with more demand, sun and wind than the real one (in one case, 5 days: demand × 1.06, PV × 1.14, wind × 1.45; now × 1.002, × 1.000, × 1.007). It then overrated renewable energy (95 % RE in the master against 65 % in the hourly dispatch of the same plan) and retired thermal plants the year still needed.

### 8.1b Critical Days

**Julia functions**: `critical_day_plan(demand, num_years, num_critical, min_separation, timesteps_per_day, timesteps_per_year; profiles, capacities, exclude)`, `re_supply_index(...)`, `nearest_modelled_day(...)`, `representative_day_weights(...)`, `master_day_plan(input)`

Days chosen to match the year's mean energy (RD-1) miss the days on which renewables cover the least of the demand, and with them the energy shortage of a dark, windless day: in one myopic run the dispatch shed 0.2 to 1.1 % of the yearly demand on such days (at night and early morning) while every master planned none. Besides the representative days (or TSAM periods), every master (monolithic, TSAM, stochastic, MGA, each annual master of a myopic run) models `critical_days` critical days, chosen once from the same horizon-mean data, so the same days for every year:

\[
\nu_d = \frac{1}{H}\sum_{t \in d} \Big( \frac{\bar{D}_t}{\langle \bar{D} \rangle} - \frac{\sum_p c_p \, \bar{a}_{p,t}}{\sum_p c_p \langle \bar{a}_p \rangle} \Big) \tag{CD-1}
\]

with \(\bar{D}_t\) the horizon-mean system demand, \(\bar{a}_{p,t}\) the horizon-mean renewable availability profiles of §8.1 and \(c_p\) the capacity behind each (MW: rated power of the existing renewable units plus `invest_max_power` of the renewable candidate technologies that use it; equal relative weights when there is none), \(\langle \cdot \rangle\) the annual mean. The renewable supply is thus weighted by the energy each profile can give and scaled to the annual demand; \(\nu_d\) is the share of the day's demand that renewables leave uncovered. The critical days are the days with the largest \(\nu_d\), skipping the representative days and at least `min_day_separation` days from each other (relaxed to distinct days when the year leaves too few), the most critical first.

**Weights** (`nearest_modelled_day`, `representative_day_weights`). Each critical day stands for the days of the year that are more like it than like any other modelled day, itself included. A day's shape is its steps of the two series of CD-1, \(\bar{D}_t / \langle \bar{D} \rangle\) and \(\sum_p c_p \bar{a}_{p,t} / \sum_p c_p \langle \bar{a}_p \rangle\); every day of the year is given to the modelled day, representative or critical, at the least Euclidean distance between shapes (a modelled day to itself), and

\[
\omega_c = \big| \{ d : \text{the modelled day nearest to } d \text{ is } c \} \big| \ \ge 1 \tag{CD-1b}
\]

A critical day unlike every other day of the year stands for one day; one that is the scarce end of many similar days stands for all of them, so the shortage weighs in the plan as it does in the year. With TSAM those days leave their clusters and join the critical day's period, so every weight stays a count of days (§8.5.2). The representative days start from their prior weights \(p^0\) (equal) summing to the year's days \(Y\), scaled to \(p = p^0 (Y - \sum_c \omega_c)/Y\), then corrected by \(\delta = p \circ z\) with \(\sum \delta = 0\), \(z\) minimising

\[
\Big\| \frac{1}{Y}\Big( X_r (p + \delta) + X_c \, \omega_c - X_r p^0 \Big) \Big\|^2 + 10^{-4} \|z\|^2 \tag{CD-2}
\]

where \(X_r, X_c\) hold each feature's day mean over its annual mean (system demand, each renewable profile) on the representative and critical days. The year the modelled days stand for then keeps the demand and renewable energy of the representative days alone: adding the critical days adds the shortage case without making the year darker. A weight stays at least a fifth of its prior, and the correction is dropped if it does not lower the mismatch. The runner logs the critical days' dates, the days of the year each stands for and the weighted mean of each profile on all modelled days over its annual mean.

On a critical day the master runs the same operation as on any other modelled day (storage cyclic over the day, reserves, curtailment, RE accounting, all scaled by \(\Delta t \, \omega_d\)). Benders models the same days with the same weights, each in a subproblem of its own.

### 8.2 Operational Variables


**Julia function**: `create_day_ps_vars!(model, input, year_idx, day_idx, hours, demand)`

For each year \(y\) and representative day \(d\), a full set of dispatch variables is created as described in Section 3.3. These variables are embedded within the same JuMP model as the investment variables, allowing the solver to jointly optimize investment and dispatch.

### 8.3 Operational Constraints


**Julia function**: `add_day_operational_constraints!(model, ps_vars, vars, input, year_idx, day_idx, demand, start_hour)`

The day reuses the operational-dispatch constraint builders of `power_system.jl` and `transmission_dc.jl` in economic-dispatch mode, with the capacities of §6 passed in as expressions of the investment variables: generators, batteries, reservoirs, reserves (RES-1 to RES-3, held per system as in the dispatch: one system, or one per original system of a merged run, by existing and built units, §8.3.0), inertia, power balance and curtailment. With primary energy on, the day also has the fuel block of §8.3.12 (fuel balance and electrolyzers). Rooftop solar, EVs, unit commitment and N-1 are not modelled in the master.

#### 8.3.0 Reserves of the Capacity Built

The units the master builds are existing units in the dispatch, where they hold reserve; the master counts them the same way, linear in the investment variables. In the headroom of RES-3 of each system (the free capacity of its reservable units) the master adds, at every bus of the system and step \(t\) of the day (for the candidates, the bus's share \(\phi_n\) of its site's capacity and dispatch, §3.1):

\[
H^{build}_{n,t} = \sum_{k \in \mathcal{K}^{res}} \left( \alpha_{k,t',n} \, \bar{P}^{tech}_{y,k,n} - P^{tech}_{k,n,t} \right) + \sum_{k \in \mathcal{B}^{res}_{tech}} \phi_n \left( \rho^{bt}_{k,s,t} + \kappa^{bt}_{k,s,t} \right) \tag{RES-M1}
\]

\[
\kappa^{bt}_{k,s,t} \leq P^{bt,ch}_{k,s,t}, \qquad
\rho^{bt}_{k,s,t} + P^{bt,dis}_{k,s,t} \leq a^{bt}_{k,t',s} \, \bar{P}^{bt}_{y,k,s}, \qquad
\rho^{bt}_{k,s,t} \, \frac{\tau_s}{\eta^{dis}_k} + \kappa^{bt}_{k,s,t} \left( \eta^{ch}_k \min(\tau_s, \Delta t) + \frac{\max(\tau_s - \Delta t, 0)}{\eta^{dis}_k} \right) \leq E^{bt}_{k,s,t} - \underline{e}_k \, \bar{E}^{bt}_{y,k,s} \tag{RES-M2}
\]

with \(\mathcal{K}^{res}\) the `reservable` technologies that are not variable renewables (GEN-1b in [Operational Dispatch](operational-dispatch.md#gen-1-generator-capacity-limits); \(\alpha\) their availability profile, as the dispatch reads it for the generators they become) and \(\mathcal{B}^{res}_{tech}\) the `reservable` battery technologies (\(a^{bt}\) their availability). A battery technology holds, per site \(s\), the charge it can cut \(\kappa^{bt}_{k,s,t}\) and the discharge \(\rho^{bt}_{k,s,t}\) it can add within the power built, both within the energy the step's schedule leaves above its minimum, for \(\tau_s\) hours: the rule of the dispatch's batteries (RES-0a, RES-0b in [Operational Dispatch](operational-dispatch.md#reserve-constraints)), with \(\tau_s\) the longest `reserve_duration` of the site's nodes (`bat_tech_res…[k,node,step]`, `bat_tech_res_cut…[k,node,step]`; rows `bt_reserve_power_*`, `bt_reserve_cut_*`, `bt_reserve_energy_*`, written for the steps that require a reserve). With \(\tau_s = 0\) the site holds \(a^{bt} \bar{P}^{bt} - P^{bt,dis} + P^{bt,ch}\). Existing batteries hold reserve by RES-0a and RES-0b with their power and energy in service that year. In a TSAM period linked to the others the energy is the period's own level. The dynamic capability (RES-2) gains `dynamic_reserve_contribution` × \(\bar{P}^{tech}_{y,k,n}\) and × \(a^{bt}_{k,t',n} \, \bar{P}^{bt}_{y,k,n}\). Existing generators hold \(\bar{P}^{cum}_{y,g,n} \, \alpha_{g,t',n} - P^{day}_{g,n,t}\), their capacity in service times availability, as in the dispatch (earlier versions left out the availability). Variable renewable technologies (sun, wind, ocean, run-of-river water) hold no reserve, as variable renewables in the dispatch; a biomass or geothermal technology does. Before this, a plan whose firm capacity was all built paid the reserve shortfall in every representative day although its units would hold the reserve in the dispatch. The Benders subproblems add the same terms; the duals of the headroom and dynamic-capability constraints, each times its coefficient, enter the capacity gradients of the cut.

#### 8.3.1 Power Balance

For each bus and time step (DC-1 with these extra terms, or PB-1 on a single bus):

\[
\sum_{g} P^{day}_{g,n,t} + \sum_k P^{tech}_{k,n,t} + \sum_{b} P^{dis,day}_{b,n,t} + \sum_k \left( P^{bt,dis}_{k,n,t} - P^{bt,ch}_{k,n,t} \right) + L^{day}_{n,t} = D^{day}_{n,t} + \sum_{b} P^{ch,day}_{b,n,t} + \sum_{\ell} K_{n,\ell} f^{day}_{\ell,t} \tag{PB-1}
\]

where the demand at bus \(n\) is the parent node's demand times the bus demand fraction:

\[
D^{day}_{n,t} = D_{t, \text{parent}(n)} \cdot \alpha_n \tag{PB-2}
\]

\(L^{day}_{n,t} \leq D^{day}_{n,t}\) as in the dispatch (PB-1b). The sectoral loss of load \(L^{sec,day}\) is a split of \(L^{day}\) (SEC-2 below), not a separate injection, so a day sheds at most its demand. Curtailment does **not** appear in the power balance.

#### 8.3.2 Generator Capacity Linked to Investment

\[
P^{day}_{g,n,t} \leq \bar{P}^{cum}_{y,g,n} \cdot \alpha_{g,t',n} \qquad \forall\, g \tag{GEN-1}
\]

\[
P^{tech}_{k,n,t} \leq \bar{P}^{tech}_{y,k,n} \cdot \alpha_{k,t',n} \qquad \forall\, k \tag{GEN-2}
\]

where \(t' = \text{mod1}(\text{start\_hour} + t - 1,\; T_{avail})\) maps the representative day step to the availability profile (`tech_cap_t*_n*_ts*_y*_d*` for technologies, one row per site). Every technology has its availability \(\alpha_{k}\) (1 without a profile): the capacity factor of a renewable, the derates and scheduled outages of a dispatchable one, as the generator it becomes in the dispatch. Earlier versions capped a non-renewable technology at its full built capacity, so the master counted on energy the dispatch then did not have. An existing generator's \(\alpha_{g,t',n}\) is its profile times its **scheduled outages** (`outage_schedule`) at that step, as the dispatch folds them into availability: each window's availability over its hours of the horizon (hour 0 = 1 January of the first planning year; a recurring window every year; a window with a node only at that node's buses), a step partly inside a window derated in proportion (`gen_outage_factors`, `master_outage_factor`). Existing batteries take their whole-unit outages on their charge and discharge power the same way (`bat_outage_factors`). The adequacy credit (CAP) and the existing renewables' energy of RE-3c count them too. This holds for every master: perfect foresight, stochastic, MGA, Benders (subproblems and operating bound) and each annual master of a myopic run. Earlier versions applied the outages in the dispatch only: in one case a solar fleet of 729 MW is out until each park is commissioned, 0.58 TWh in the year instead of 1.18 TWh, and the master counted the 1.18 TWh (RE 15.0 % in the master against 12.1 % in the dispatch). Ramp limits (GEN-3) apply to existing generators; minimum generation, commitment and minimum up/down times do not.

#### 8.3.3 Battery Constraints Linked to Investment

For existing batteries (via `add_battery_constraints!` with capacity overrides):

\[
P^{dis,day}_{b,n,t} \leq \bar{P}^{bat,cum}_{y,b,n} \, a^{bat}_{b,n,t'}, \qquad P^{ch,day}_{b,n,t} \leq \frac{\bar{P}^{ch}_{b,n}}{\bar{P}^{bat}_{b,n}} \, \bar{P}^{bat,cum}_{y,b,n} \, a^{bat}_{b,n,t'}, \qquad \underline{e}_{b,n} \bar{E}^{cum}_{y,b,n} \leq E^{day}_{b,n,t} \leq \bar{e}_{b,n} \bar{E}^{cum}_{y,b,n} \tag{BAT-1}
\]

with \(a^{bat}\) the battery's availability profile at the day's step \(t'\) (1 without one), \(\bar{P}^{ch}_{b,n}\) its `MaxChargePower`, and \(\underline{e}_{b,n} = 1 -\) `max_DoD` and \(\bar{e}_{b,n}\) (1) its SOC bounds as fractions of the energy, the dispatch's. Earlier versions let the master use the whole energy, from 0 to 100 %, which with the default `max_DoD` of 0.9 is 11 % more than the dispatch can use, so the master built less battery energy than the dispatch needed. The charge power is the discharge power in service (CUM-2: degraded, or life-extended) times the battery's own charge-to-discharge ratio (`battery_charge_ratio`), as the dispatch degrades both ratings alike and the life extension scales `MaxChargePower` with the MW kept. Earlier versions bounded the charge by the discharge power, so a battery that charges slower than it discharges recharged faster in the master than in the dispatch. Charge and discharge follow the dispatch's ramp limits (BAT-9) within the day, each on its own rating, and only `reservable` batteries hold reserve, up to \(\bar{P}^{bat,cum}_{y,b,n} \, a^{bat}_{b,n,t'}\) (§8.3.4).

\[
E^{day}_{b,n,t+1} = E^{day}_{b,n,t} + \left( \eta^{ch}_{b,n} P^{ch,day}_{b,n,t} - \frac{P^{dis,day}_{b,n,t}}{\eta^{dis}_{b,n}} \right) \Delta t \tag{BAT-2}
\]

\[
E^{day}_{b,n,H+1} = E^{day}_{b,n,1} \tag{BAT-M}
\]

The day ends at the level it starts with (`bat_soc_cyclic_*`), and the model chooses that level for each day, within the battery's SOC bounds, as GenX does for its short-duration storage. Closing the day creates no energy, whatever the weight of the day. `soc_initial` is the dispatch's: the level at the start of a year. Earlier versions fixed the level of every day of every year at `soc_initial`, which the dispatch, where the windows hand their level on, does not; with TSAM inter-period linking the period starts at a free level and ends at that level plus its intra-period change instead (`bat_soc_link_*`, §8.5.3). There is no self-discharge or spillage in the master. Charge and discharge share the converter as in the dispatch (BAT-6 of the [Operational Dispatch](operational-dispatch.md), `add_shared_power_limit!`):

\[
\frac{\bar{P}^{bat}_{b,n}}{\bar{P}^{ch}_{b,n}} \, P^{ch,day}_{b,n,t} + P^{dis,day}_{b,n,t} \leq \bar{P}^{bat,cum}_{y,b,n} \, a^{bat}_{b,n,t'} \tag{BAT-6}
\]

Earlier versions limited each flow on its own, so a master day ran both at full power in a step with a surplus curtailed at a cost, which the dispatch's converter does not allow.

Battery technologies have the same structure (`add_battery_tech_day!`: `bt_pow_cap_*`, `bt_soc_cap_*`, `bt_soc_dyn_*`, `bt_soc_cyc_*`), with charge plus discharge bounded by \(\bar{P}^{bt}\) × the technology's availability (one row, `bt_pow_cap_*`: the technology charges and discharges at the same power, and the power is a variable, so the row holds both flows' limits), the technology's ramp limits on charge and discharge (BAT-9 with \(\bar{P}^{bt}\)), SOC between \(\underline{e}\,\bar{E}^{bt}\) and \(\bar{e}\,\bar{E}^{bt}\) (`bt_soc_cap_*`, `bt_soc_min_*`; \(\underline{e} = 1 -\) `max_DoD` of the technology), and the same free daily level (BAT-M), or, with TSAM inter-period linking, the change over the period (`bt_soc_link_*`, §8.5.3); their SOC dynamics are multiplied by \(\Delta t\) as in BAT-2. A `reservable` battery technology holds reserve as the battery it becomes in the dispatch (§8.3.4).

#### 8.3.4 Transmission Constraints Linked to Investment

\[
-\bar{F}^{cum}_{y,\ell} \leq f^{day}_{\ell,t} \leq \bar{F}^{cum}_{y,\ell} \tag{TRX-1}
\]

The flows follow the DC power flow of the dispatch (Kirchhoff's voltage law DC-2), on the dispatch's network: in every network of more than one bus, the lines of the line data (the links of the adjacency matrix when there is none) and the transformers. Earlier versions built the master's network only with line data, so buses joined by transformers alone were islands in the plan. A candidate corridor of 0 MW that can be built is not fixed to zero flow: it is a link, which carries up to what is built on it and is outside Kirchhoff's voltage law until it exists (see [DC Power Flow](dc-power-flow.md), DC-2).

!!! note "Transmission losses in the Master Problem"
    The master uses `loss_model` like the dispatch, on the same lines and transformers. With the default quadratic losses a line never loses more than its flow does, so surplus renewable energy is curtailed (and counts toward `max_curtailment_ratio`) rather than lost on the lines; the master is then solved several times. See [DC Power Flow -- Transmission Losses](dc-power-flow.md#transmission-losses).

#### 8.3.5 Renewable Energy of the Day

Each representative day adds its renewable and total generation, its net imports and its demand per system, scaled to the year, to \(E^{RE}_{\sigma,y}\), \(G_{\sigma,y}\), \(I_{\sigma,y}\) and \(D_{\sigma,y}\) of the annual target RE-2 (`system_day_renewable`, `system_day_generation`, `system_net_imports`, `system_day_demand`). There is no per-day RE constraint.

#### 8.3.6 Annual Curtailment Limit

When `max_curtailment_ratio < 1.0`, the curtailment of each system's existing variable renewables and candidate variable renewable technologies (\(\mathcal{K}_{VRE}\)) over the year is limited to a fraction \(\bar{\kappa}\) of its renewable generation over the year (`add_curtailment_limit!`, `max_curtailment_s{σ}_y{y}`):

\[
\sum_{d} w_d \Big[ \sum_{n \in \sigma,t} CU^{day}_{n,t} + \sum_{k \in \mathcal{K}_{VRE},n \in \sigma,t} \left( \bar{P}^{tech}_{y,k,n} \alpha_{k,t',n} - P^{tech}_{k,n,t} \right) \Big] \leq \bar{\kappa}\, E^{RE}_{\sigma,y} + \theta_{\sigma,y} A_{\sigma,y} + Z_{\sigma,y} \tag{CURT-1}
\]

with \(w_d\) the weight of each representative day or TSAM period in the year and \(E^{RE}_{\sigma,y}\) the year's renewable generation, as in RE-2 (`system_day_curtailment`, `system_day_renewable`; the constraint is divided by the largest \(w_d\), so for representative days it is the plain sum over the days). Single days may curtail more than \(\bar{\kappa}\) as long as the year stays within it: a sunny day's surplus is set against the days that use all their renewable output. Each system of a merged run has its own limit, each scenario of a stochastic master its own, and a myopic year's master its year's. \(Z_{\sigma,y} \geq 0\) (`curtailment_excess_s{σ}_y{y}`, MWh/year) is the curtailment above the limit, an operating cost of the year at \(c^{CU,exc}\) = max(10⁴ \$/MWh, 100 × the dearer of the RE shortfall price and \(c^{CU}\)) (`curtailment_excess_penalty`, floor `CURTAILMENT_EXCESS_PENALTY`; a stochastic scenario's multipliers included): far above the RE shortfall price and what avoiding a MWh of curtailment usually costs, so a dear shortfall price never buys curtailment above the limit to meet an RE target (a fixed 10⁴ \$/MWh did when the shortfall price was above it), so the master pays it only where nothing else can hold the limit, for instance when existing renewables must curtail more than the limit allows, a line with quadratic losses being unable to discard their surplus (§8.3.4). The master then stays feasible, and a WARNING names each system and year with its excess (GWh/yr) and renewable generation (above the limit's tolerance, 10⁻³ MWh/yr + 10⁻⁶ of its renewable generation). When the limit can be met, \(Z_{\sigma,y} = 0\) and the plan is the one of a hard limit. The Benders decomposition shares the limit out among its days and prices the excess in the same way (§11b). Earlier versions held CURT-1 as a hard constraint, and such a master was infeasible. The limit pushes investment towards storage rather than relying on curtailment to manage surplus RE. The curtailment of existing renewables that the RE growth cap forces is exempt: \(\theta_{\sigma,y} A_{\sigma,y}\) (RE-3c) is added to the right side. The operational dispatch has no such cap; it prices curtailment at `curtailment_cost`. With the cap on, the candidates' curtailment \(\bar{P}^{tech}_{y,k,n} \alpha_{k,t',n} - P^{tech}_{k,n,t}\) is also charged at \(c^{CU}\) in the day's cost, like \(CU^{day}\) in OBJ-5. Earlier versions held the limit on every representative day, over all systems together: a year far below its limit was infeasible when one of its days curtailed more (with Benders, a year curtailing 226.7 GWh against a limit of 580.8 GWh, because one of its five days curtailed more than 5 %).

#### 8.3.7 Sectoral Loss-of-Load Bounds

Each sector's load shedding cannot exceed the sector's demand at that bus and step (`lol_sec_ub_{s}_y*_d*_n*_t*`):

\[
L^{sec,day}_{s,n,t} \leq \max\left(0,\, D^{sec}_{s,\text{parent}(n),t} \cdot \alpha_n \right) \qquad \forall\, s,\, n,\, t \tag{SEC-1}
\]

The bus's load shed splits into the sectors' shed plus a remainder bounded by the bus demand that no sector accounts for (`lol_sec_sum_*`, `lol_sec_residual_*`):

\[
0 \;\leq\; L^{day}_{n,t} - \sum_{s} L^{sec,day}_{s,n,t} \;\leq\; \max\Big(0,\, D^{day}_{n,t} - \sum_{s} D^{sec}_{s,\text{parent}(n),t} \cdot \alpha_n\Big) \qquad \forall\, n,\, t \tag{SEC-2}
\]

Sectoral demand is scaled by the year's demand growth like \(D^{day}\). The Benders subproblems use the same constraints.

#### 8.3.8 Converters

AC/DC and frequency converters enter the day's bus balances as in the dispatch (`add_converter_constraints!`): converter \(c\) carries \(P^{c,1}_{c,t} \geq 0\) from its first to its second end and \(P^{c,2}_{c,t} \geq 0\) back, each delivered with its efficiency, within its capacity this year:

\[
P^{c,1}_{c,t} + P^{c,2}_{c,t} \leq \bar{P}^{conv}_{c} + \sum_{y' \leq y} I^{conv}_{y',c} \tag{CONV-1}
\]

A converter joins its two buses (its two nodes when it names no bus), as in the dispatch: the one between the AC and the DC bus of an HVDC terminal and the one between two grids of different frequency count, also when both ends sit in one node. One with both ends on the same bus joins nothing and is left out (`master_converter_index`). What the master builds on a converter reaches the same converter in the dispatch.

#### 8.3.9 Flow Cost of Inter-System Links

An electrical inter-system link charges `distance_km` × `cost_per_mw_km` per MWh it carries. It is the `flow_cost` of the link's line, and the day's cost includes \(c^{flow}_\ell |f^{day}_{\ell,t}|\) for each line \(\ell\) with a flow cost, with \(|f|\) an auxiliary variable above \(\pm f\). As in the dispatch, each line pays its own cost: other lines and transformers between the same buses pay none.

#### 8.3.10 Start-ups (LP)

When the dispatch commits units (`master_problem.use_uc_in_dispatch`), each generator the dispatch commits (every one but a variable renewable: thermal, biomass, geothermal, reservoir hydro) with a start-up cost or a minimum power gets an online capacity \(U_{g,n,t}\) (MW), a continuous relaxation of the dispatch's on/off status:

\[
U_{g,n,t} \leq \bar{P}^{cum}_{y,g,n}, \qquad \underline{p}_{g,n} U_{g,n,t} \leq P^{day}_{g,n,t} \leq U_{g,n,t}, \qquad SU_{g,n,t} \geq U_{g,n,t} - U_{g,n,t-1} \tag{SU-1}
\]

with \(U_{g,n,0} = U_{g,n,H}\) (the day repeats). Starting the whole unit (\(SU = \bar{P}_{g,n}\), its degraded rated power this year) costs one `start_up_cost`, as one start in the dispatch. Minimum up and down times are not modelled, and candidate technologies have no start-ups in the master. With economic dispatch (the default) the dispatch has no start-up cost and neither has the master.

#### 8.3.11 CO2 Budget

Each system's annual CO2 budget holds in the master as in the dispatch (one budget per system in a merged run, `co2_budget_groups`; one over all nodes otherwise). The emissions of the generators and candidate technologies at the system's nodes, over the representative days scaled to the year like their cost, stay within the budget plus a violation slack:

\[
\frac{\Delta t \cdot H_{year}/24}{D_r} \sum_{d} \sum_{t} \Big( \sum_{g,n \in \sigma} e_{g,n} P^{day}_{g,n,t} + \sum_{k,n \in \sigma} e_{k,n} P^{tech}_{k,n,t} \Big) \leq B_\sigma + V_{\sigma,y} \tag{CO2-1}
\]

(\(\Delta t \cdot w_p\) for a TSAM period), with \(e\) the emission factor per MWh of electricity (`co2_per_mwh`). \(V_{\sigma,y}\) is charged at the system's `co2_budget_violation` penalty in \(C^{op}_y\). A budget that is disabled or not finite adds nothing.

<a id="fuel-block"></a>

#### 8.3.12 Fuel Balance, Fuel Infrastructure and Electrolyzers

**Julia file**: `master_fuel.jl` (`add_master_fuel_day!`). Active whenever primary energy is: `enable_primary_energy: true` and the system has `primary_energy_sources` or `fuel_entry_points`, the same switch as the dispatch's fuel model.

On each representative day (or TSAM period) the master builds the dispatch's own [primary-energy model](primary-energy.md) for that day, with the same fuel prices, import costs, supply limits, tanks, routes, non-electric demand and penalties, so master and dispatch charge the same fuel costs. Three things differ, because a representative day is not a chronological window:

- each tank ends the day at the level it started with (`hr_storage_cyclic_*`, also for TSAM periods), so drawing it down is worth nothing;
- route shipments arrive the same day (no transit delay: in a cyclic day a delayed shipment that left in the last steps would never arrive, and with one supply period a day the flow leaves evenly, so wrapping the delay around the day would deliver the same);
- the supply-limit period is the day, which is the dispatch's default 24 h `primary_energy_resolution`.

Supply limits and disruption windows use the day's absolute horizon hours, as in the dispatch.

As in the dispatch, a fuel has variables and rows only at the nodes that need them ([constraint catalog](../reference/constraint-catalog.md)): its balance where it reaches (a tank, a route end, a unit or a candidate's site that burns it, a non-electric demand), its level where a tank is configured or was built in an earlier year, its coverage where it is burnt. An existing unit burns fuel at the nodes of its buses, a candidate technology at the nodes of its sites. The master builds a tank only where one is configured and route capacity only on the routes, so a build never needs another node. `Hydrogen` keeps every node, where the electrolyzers' output goes. Earlier versions built every fuel and every unit's fuel at every node of every day; a tank's starting share (`initial_level`, 0.5 by default at every node) also counted as a tank where there was none. On a case of 136 nodes (7 fuels, 8 days of 24 h) the fuel block added 746,439 rows and 1,409,686 columns to the master, now 292,287 and 288,527, with the same optimum. Presolve removed the same variables and rows before, so the solver's model and its barrier time are the same.

**Fuel-coupled units.** A generator or candidate technology whose fuel is in the model (it has an `energy_content`) burns tank fuel: \(\sum_{b \in n} \Delta t \, P_{g,b,t} = \kappa_g W^{elec}_{g,n,t}\) at each node \(n\) where it has buses (a candidate: the nodes of its sites), with \(\kappa_g\) = `eff_at_rated` × `energy_content` (for a unit at several nodes, `eff_at_rated` averaged over the nodes where it has rated power, weighted by that power; PE coupling, `pe_coupling_gen*` and `pe_coupling_tech*`). Like the dispatch, the master then does not also charge such a unit its flat `fuel_cost`: the fuel is paid through the fuel balance, at the fuel's price plus the node's import cost. A unit with a fuel-cost curve keeps its curve.

**Electrolyzers.** Each electrolyzer draws power at its bus (`op_y*_d*_elz`), a load in the power balance, capped at its existing plus built power and ramp-limited as in the dispatch. Its hydrogen fills the node's `Hydrogen` tank. Without a `Hydrogen` fuel it is only a load. Without primary energy the master has no electrolyzers.

**Investments** (per investment-period start year \(y\)): fuel storage \(I^{stor}_{f,n,y}\) (`fuel_storage_inv_y{y}_{fuel}`), route capacity \(I^{trans}_{f,r,y}\) (`fuel_transport_inv_y{y}_{fuel}`) and electrolyzer power \(I^{elz}_{e,b,y}\) (`elz_inv_y{y}_e{e}`), within the expansion limits of [PE-5d](primary-energy.md) and `invest_max_power` on the power in service (a retired build frees its room, as TECH-1). A node, route or bus without room to build has no variable. Fuel capacity stays in service for the rest of the horizon. An electrolyzer build retires after its `life_time`. Costs:

| Cost | Charged as | Where |
|---|---|---|
| Fuel storage | `investment_cost` of the tank's `fuel_infrastructure` storage facility × units, as annuities over its `lifetime` | investment cost (§5.1) |
| Route capacity | `investment_cost` of the route's `fuel_infrastructure` pipeline × km × units/day, as annuities over its `lifetime` | investment cost (§5.1) |
| Electrolyzer power | `invest_cost` × MW, as annuities over its `life_time` | investment cost (§5.1) |
| Electrolyzer fixed cost | `fixed_cost` (\$/MW·yr) × (rated + built and not yet retired) MW, once per year | existing-asset cost (§5.1b) |
| Fuel bought, route transport, fuel shortfall and excess, unmet non-electric demand | as in the dispatch | day cost |
| Electrolyzer variable and water cost | \(\Delta t\,(c^{var}_b + c^{water}\,h_b)\,P^{elz}_{b,t}\), with \(h_b\) the kg of hydrogen per MWh | day cost |

The day's fuel cost is already in \$ (fuel amounts per step), so it is scaled to the year by \((H_{year}/24)/|\mathcal{D}_y|\), or by the TSAM period weight, without the \(\Delta t\) of SCALE-1.

**Hand-off to the dispatch.** The master is the only model that builds fuel infrastructure and electrolyzers. Each dispatch year receives the storage and route capacity in service that year as existing capacity (`cumulative_capacities` of the fuel model), and the built electrolyzer power is added to each electrolyzer's `rated_power`. A myopic master starts each year from what earlier years built and is still in service (storage and routes never retire; an electrolyzer build retires after its `life_time`, as in perfect foresight), with less room to build by everything built so far. A run without a master (`economic_dispatch` or `unit_commitment` mode) builds no fuel infrastructure.

### 8.4 Cost Scaling


Each representative day's operational cost is scaled to approximate annual costs:

\[
C^{op}_y = \Delta t \sum_{d \in \mathcal{D}_y} \omega_d \, C^{day}_{y,d} \tag{SCALE-1}
\]

with \(\omega_d = (H_{year}/24)/D_r\) for every day without critical days (§8.1b).

**Julia function**: `add_representative_days_validation!(model, vars, input, targets)` orchestrates the creation of variables, constraints, and cost expressions for all representative days across all years.

### 8.5 Time-Series Aggregation Method (TSAM)


When `use_tsam = true`, the peak-demand-based day selection (Section 8.1) is replaced by data-driven clustering with seasonal storage (inter-period linking). As the representative days, the periods are chosen once, by clustering the horizon-mean demand and renewable availability, and every year (and every annual master of a myopic run) uses the same periods, weights and day map with its own demand and profiles. The critical days (§8.1b) are added as periods of their own: each leaves its cluster with the days of the year nearest to it (CD-1b), and the clusters' weights drop by the days that leave (`with_critical_days`).

**Python function**: `compute_tsam_periods()` in `models/tsam.py`
**Julia function**: `add_tsam_periods_validation!(model, vars, input, targets)`

#### 8.5.1 Clustering Algorithm

The annual demand series is reshaped into daily blocks and clustered using k-medoids (default) or k-means:

1. Build feature matrix \(F \in \mathbb{R}^{365 \times (H \cdot N)}\) from daily demand blocks
2. Optionally concatenate normalized availability profiles as additional features
3. Standardize features (zero mean, unit variance)
4. Apply k-medoids: select \(K\) cluster medoids as representative periods
5. Assign each original day to the nearest cluster; each medoid belongs to its own cluster (a k-means cluster left empty takes its representative day), so no cluster is empty

#### 8.5.2 Period Weights

Each representative period \(p\) has a weight equal to its cluster size, the number of days of the year that map to it:

\[
w_p = |\mathcal{C}_p| = \big|\{d : k(d) = p\}\big|, \qquad \sum_{p=1}^{K} w_p = 365 \tag{TSAM-W}
\]

with \(k(d)\) the period of day \(d\) (`TSAMResult.day_period`, passed to Julia as `tsam_day_period`). A critical day is a period of its own, with the days of the year nearest to it (\(w_c = \omega_c\), CD-1b), which leave their clusters (\(w_p\) that many less). Earlier versions corrected the TSAM weights with CD-2 into fractions; the seasonal storage (§8.5.3) needs them to be the day counts, and the renewable energy is matched by TSAM-R instead.

The operational cost scaling becomes:

\[
C^{op}_y = \sum_{p=1}^{K} w_p \cdot C^{day}_{y,p} \tag{TSAM-COST}
\]

This replaces the uniform \(365/N\) scaling (SCALE-1). Only the scaling differs: each period's \(C^{day}_{y,p}\) is the same cost as for a representative day, including the reserve and inertia shortfall penalties.

#### 8.5.2b Renewable Energy Matching

**Python functions**: `rescale_profile_periods()`, `rescale_periods_to_year()` in `models/tsam.py`; `MasterProblemAdapter._tsam_energy_matched()`

The medoids minimise the clustering distance, not the energy error: weighted by the cluster sizes, the periods can hold more or less sun and wind than the year (in one case, 12 periods: PV × 1.08, wind × 0.87, demand × 1.003). Once the periods and their weights are fixed (the critical days included, TSAM-W), each renewable availability profile the master reads (renewable generators and renewable candidate technologies; the profile of each node, for each modelled year: the year's block of a multi-year profile, once for a one-year profile) is rescaled on the periods so that its weighted energy is the year's:

\[
\sum_{p \notin \mathcal{C}} w_p \sum_{t \in p} \min\!\big(s \, \alpha_t,\ \bar{\alpha}\big) + \sum_{c \in \mathcal{C}} w_c \sum_{t \in c} \alpha_t = \frac{\sum_p w_p T_p}{T_{year}} \sum_{t \in year} \alpha_t \tag{TSAM-R}
\]

with \(\alpha_t\) the original availability, \(\mathcal{C}\) the critical days, \(T_p\) the steps of a period and \(\bar{\alpha}\) the cap: full availability, 1 (or the profile's own maximum where it exceeds 1). \(s\) is found as the `tsam` library does: scale the uncapped steps by one factor, cap those that exceed \(\bar{\alpha}\), spread the energy they cannot take over the remaining uncapped steps, repeat until no further step reaches the cap. The shape of each period is kept (a step at 0 stays 0); only the rows of the periods change, so the dispatch and the rest of the year are untouched. The critical days are not rescaled: they exist to be extreme, and raising their renewable supply to the mean would erase the shortage they represent; the other periods carry their share of the correction, so TSAM-R holds over all periods. When every step of the periods reaches the cap and the year's energy is still not reached, the residual stays and is logged.

The runner logs the weighted mean of each profile on the periods over its annual mean before the rescaling ("TSAM periods (before rescaling the renewable profiles) mean / annual mean: …") and after it ("TSAM periods with the renewable profiles rescaled to the year's energy, mean / annual mean: …", 1.000 unless the cap stopped a profile, named in a separate line). The demand is not rescaled: the demand is the main clustering feature and its periods stay close to the year (in the same case × 1.003 over the horizon, at most 0.9 % off in any year). A series still off by more than 10 % after the rescaling (the demand, or a profile held back by the cap) gives a warning that advises more TSAM periods (`tsam_num_periods`). The adequacy credit (CAP) reads the same profiles: the minimum of a variable renewable's profile, or a dispatchable renewable's mean over the peak steps, may move slightly when those steps fall on a period.

#### 8.5.3 Seasonal Storage (Inter-Period Linking)

Each period's cost, energy balance, CO2, RE target and curtailment count \(w_p\) times in the year; its storage must count as often. The master uses the superposition of inter- and intra-period states of Kotzur et al. [**[85]**](../reference/bibliography.md#ref85) for every existing battery (at a bus where it has energy in service that year), every battery technology (at a [site](#candidate-sites) where it can have energy in service that year) and every reservoir, per year (and per scenario of a stochastic master). A battery or battery technology with `inter_period_linking: false` is left out: each of its periods is cyclic on its own (BAT-M).

**Intra-period state.** Period \(p\) keeps its own trajectory \(E^{(p)}_{t}\), \(t = 1 \ldots H+1\) (BAT-2, or the reservoir balance HYD-1), from a free start level \(s_p \ge 0\) (`soc_start_*`, `reslvl_start_*`; for a battery technology its own first level, `bat_tech_soc_*[…,0]`) to

\[
E^{(p)}_{H+1} = \rho_p \, s_p + \Delta_p \tag{TSAM-SOC1}
\]

with \(\Delta_p\) free (`soc_delta_*`, `bt_soc_delta_*`, `reslvl_delta_*`), the period's change of a storage started empty, and \(\rho_p = (1-\epsilon)^{H}\) the decay of a level over the period by the reservoir's evaporation \(\epsilon\) per step (1 for a battery: the master has no self-discharge). The period's highest and lowest level relative to its start:

\[
l_p \le E^{(p)}_{t} - (1-\epsilon)^{t-1} s_p \le u_p \quad t = 2 \ldots H+1, \qquad l_p \le 0 \le u_p \tag{TSAM-SOC2}
\]

(`soc_intra_max_*`, `soc_intra_min_*`, the same with `bt_soc_` for the battery technologies and `reslvl_` for the reservoirs).

**Inter-day state.** \(S_d\) (`soc_inter_*_d{d}`, `bt_soc_inter_*_d{d}`, `reslvl_inter_*_d{d}`), the level at the start of day \(d = 0 \ldots 364\), runs through every day of the year on the period of that day, year-cyclic:

\[
S_{d+1} = \rho_{k(d)} \, S_d + \Delta_{k(d)}, \qquad S_{365} \equiv S_0 \tag{TSAM-CHAIN}
\]

\[
S_d + u_{k(d)} \le \overline{E}, \qquad \rho_{k(d)} \, S_d + l_{k(d)} \ge \underline{E} \tag{TSAM-CAP}
\]

so the level within each day, \(S_d\) plus the period's swing, stays within the storage's range: \([\underline{e}_{b,n}, \bar{e}_{b,n}] \times \bar{E}^{cum}_{y,b,n}\) for a battery (its SOC bounds of BAT-1 × its energy in service that year, CUM-2, the period's own SOC bound BAT-1: the rated energy within its lifetime, afterwards the life-extended energy, `battery_energy_in_service`), \([\underline{e}, \bar{e}] \times \bar{E}^{bt}\) for a battery technology (the energy built up to that year and still within its lifetime, degraded by its age, CUM-3, `bat_tech_site_energy`), \([\underline{\ell}, \overline{\ell}] \times\) the in-service reservoir capacity (existing + built, `reservoir_in_service`) for a reservoir. With evaporation the two rows are sufficient conditions (the decay of \(S_d\) within the day lies between 1 and \(\rho\)); without, they are exact. Summing TSAM-CHAIN over the year (no losses):

\[
\sum_{d} \Delta_{k(d)} = \sum_{p} w_p \, \Delta_p = 0
\]

the weighted net charge of each storage is zero, as for a real year: a battery's weighted discharge is \(\eta^{ch}\eta^{dis}\) times its weighted charge, a reservoir's weighted release equals its weighted inflow minus spill. This holds only because each period's count in the day map equals its weight; `tsam_day_map` checks it (one period per day of the year, every value a period, counts = weights) and raises otherwise.

A reservoir whose turbine power depends on its head (`reservoir_head_min_factor` < 1) reads the head from the period's own level. Each period's start level is then bounded by the inter-day state of each of its days, \(s_p \le S_d\) for \(k(d) = p\) (`reslvl_inter_*_head_d{d}`), so the period's level never exceeds the reservoir's on any day it stands for and the head is not overstated.

Size per linked storage and year: \(D\) inter-day variables and \(3D\) rows (\(D\) = 365; \(4D\) with head dependence), plus 4 variables and \(2H\) rows per period (3 variables for a battery technology). A battery the master builds thus shifts energy between days as an identical existing one. Earlier versions closed each period of a battery technology on itself, so what the master built could not carry energy from one day to another, and a battery built in one myopic year was linked from the next.

Earlier versions chained the \(K\) periods once each, in chronological order, between \(K+1\) boundary levels, while their costs and energy balances counted \(w_p\) times. A period that discharged on the chain counted that discharge \(w_p\) times in the energy balance, and the one that recharged it counted it its own \(w\) times: \(\sum_p w_p \Delta_p \ne 0\), energy from nowhere. In one master of the year 2049 (12 periods + 3 critical days) the weighted change of stored energy was −1.28 TWh/yr, and an existing battery's weighted net discharge +170 GWh/yr, making the master's renewable share several points higher than the dispatch's.

When `tsam_inter_period_linking = false`, each period of every storage is cyclic on its own (BAT-M), and only the weighted cost scaling is active.

---


## 9. NPV-Based Iterative Retirement


**Julia function**: `solve_with_npv_iteration(input; max_iterations=5, npv_threshold=0.0)`
**Run setting**: `npv_retirement` (system settings, off by default), with `npv_retirement_max_iterations` and `npv_retirement_threshold`.

With `npv_retirement` on, a `development` run checks after the master solve whether each existing generator and battery pays for itself in the solved plan, retires for the whole horizon the units that do not, and solves the master again. Off, the master retires units by age and life extension only (Sec. 7.6) and the run is unchanged. The runner applies it to every master mode: the monolithic master, Benders decomposition, the stochastic master and each annual master of a myopic run (a unit a myopic year retires stays retired in the later years, which do not charge its decommissioning again; only the original units are checked, not earlier years' builds). With MGA, the NPV retirement runs first and the alternatives keep its retirements.

### 9.1 Algorithm


```
1. Solve the master
2. Loop:
   a. NPV of each existing unit location (generator g or battery b at bus n)
      in service in some year of the plan (NPV-1, NPV-2)
   b. Units with NPV < npv_retirement_threshold: none → stop (converged)
   c. max_iterations rounds of retirements done → stop (they are kept)
   d. Retire them for the whole horizon (9.3) and solve the master again
   e. Re-solve not optimal, curtailing more above the annual curtailment
      limit than the plan before, or costing more in total than the plan
      before (NPV-4) → undo this round and stop: the last optimal plan and
      its retirements are kept
```

A retired unit stays retired in the next rounds. The log lists each round's retired units with their NPV. When a re-solve is not optimal (retiring the units made the master infeasible, for instance), or curtails more above the annual curtailment limit than the plan before (retiring the store that held the limit, which the master pays at 10⁴ \$/MWh, §8.3.6; under the hard limit of earlier versions such a re-solve was infeasible), a warning names the units of the undone round and the reason, and the run goes on with the last optimal plan; the results list only the retirements applied. The iteration solves each master with `optimize_master!` (the solver's numerical retry, and the warning for curtailment above the limit), as the run's master solve does.

**Total cost.** A round is also undone when the re-solve costs more than the plan before: a unit can have a negative NPV at `base_lcoe` and still be the cheapest way to serve its load, so that retiring it makes the plan dearer. The master's objective (OBJ-1) holds every cost of an existing unit over the modelled years: its operating cost, and in OBJ-3b its fixed O&M on the capacity in service, life extension and decommissioning (at the end of its life, or, retired, in the first year). So the costs a retired unit avoids, and the decommissioning it pays, are already in the re-solve's objective \(Z'\). What the objective leaves out is the years past its horizon: a myopic year's master models that year only, while the NPV also values the unit's later years (NPV-3). Those years count as the NPV values them. The round \(R\) is undone when

\[
Z' > \left( Z - \sum_{u \in R} \text{NPV}^{+}_{u} \right) + 10^{-6} \left| Z - \sum_{u \in R} \text{NPV}^{+}_{u} \right| \tag{NPV-4}
\]

with \(Z\) the objective of the plan before and \(\text{NPV}^{+}_{u}\) the part of unit \(u\)'s NPV after the modelled years (0 outside myopic mode, where the comparison is between the two objectives). Keeping a unit that loses money in the later years makes the plan before dearer by that loss, and a unit that would pay there makes it cheaper. Both objectives include the master's penalties (RE-target shortfall, curtailment above the limit, budget and adequacy slacks), so a retirement that buys its saving with a penalty is undone too. Julia: `npv_round_reference_cost(result, input, units; extra_years)` (the right-hand side without the tolerance) and `cost_grew(before, after)`.

### 9.2 Unit NPV


**Julia functions**: `calculate_unit_npv(result, input, unit_type, unit_idx, node)`, `unit_npvs(result, input)`, `extract_unit_operation(model, vars, input)`

The NPV is that of keeping the unit in the solved plan, over the modelled years, discounted as the objective discounts them (OBJ-1):

\[
\text{NPV}_{g,n} = \sum_{y=1}^{Y} \frac{E_{y,g,n} \cdot p^{LCOE} - C^{op}_{y,g,n} - C^{asset}_{y,g,n}}{(1+r)^{y-1}} \tag{NPV-1}
\]

\[
\text{NPV}_{b,n} = \sum_{y=1}^{Y} \frac{\rho \cdot c^{inv,P}_{b,n} \cdot \bar{P}^{bat,cum}_{y,b,n} - C^{op}_{y,b,n} - C^{asset}_{y,b,n}}{(1+r)^{y-1}} \tag{NPV-2}
\]

- \(E_{y,g,n}\) is the energy the master dispatched the generator in year \(y\): its output on the representative days (or TSAM periods), scaled to the year as their cost is (SCALE-1, \(\Delta t \cdot\) the days each one stands for). The generation comes from the master's own operation, not from a fixed capacity factor, and already holds the unit's degradation and the end of its life (CUM-1).
- \(p^{LCOE}\) is `base_lcoe` (\$/MWh), \(\rho\) is `npv_annual_return_rate` and \(c^{inv,P}_{b,n}\) the battery's power investment cost; \(\bar{P}^{bat,cum}_{y,b,n}\) its discharge power in service (CUM-2).
- \(C^{op}_{y,g,n}\) is what the master charges the unit for that operation (\(C^{day}\), scaled the same way): its fuel (`fuel_cost`, or its offer curve), maintenance per MWh, the CO2 price on its emissions and its LP-relaxed start-ups (unit commitment in the dispatch). With primary energy on, a fuel-coupled unit pays no `fuel_cost` in the master (it burns tank fuel, §8.3.12); its NPV charges the fuel it burns at the fuel's price that year (`price_base` grown at `price_growth_rate`) per MWh it makes from a unit of fuel. The fuel system's import, transport and shortfall costs are not shared out to the units. For a battery, maintenance on the MWh charged and discharged and its throughput (or offer-curve) cost on the discharge.
- \(C^{asset}_{y,g,n}\) is the unit's share of OBJ-3b: fixed O&M on its capacity in service, life extension past its lifetime and its decommissioning in the plan (at the end of its life if that falls within the horizon).

The terms are the same expressions the objective uses (`add_gen_step_cost!`, `add_bat_step_cost!`, `build_annual_asset_cost`), evaluated at the solution: summed over the units of a system where every cost is a unit's, they make up the master's objective. In a stochastic master the NPV is the probability-weighted mean over the scenarios, each with its own operation, cost multipliers and discount rate \(r_\omega\) (STOCH-1). Benders takes the operation from the subproblems of the iteration whose plan it returns.

A unit with \(\text{NPV} <\) `npv_retirement_threshold` (\$, default 0) is retired. A unit no year of the plan keeps in service (past its lifetime, not extended) is not checked.

**Myopic mode.** Each annual master models one year \(y_0\), but the NPV covers the unit's remaining in-service years inside the planning horizon, as perfect foresight values them (`extra_years` = last horizon year − \(y_0\), `extra_unit_npv`). It is an approximation (myopic foresight): the later years' operation is not modelled but held at the solved year's level, with the yearly factors the master knows. For a later year \(y_0 + k\) while the unit is within its `life_time`:

\[
\text{NPV}^{+}_{g,n} = \sum_{k} \frac{\delta^k E_{y_0} p^{LCOE} - \delta^k \left( C^{op}_{y_0} - F_{y_0} + F_{y_0} \gamma^k \right) - c^{fix}_{g,n} \bar{P}_{g,n} (1-d)^{a_{y_0}+k}}{(1+r)^{k}} \tag{NPV-3}
\]

with \(\delta = 1-d\) the capacity degradation, \(F_{y_0}\) the fuel part of the operating cost and \(\gamma\) its yearly growth (1 + the `price_growth_rate` of the fuel it burns, from the `fuels` block or the primary-energy tank, times a stochastic scenario's `fuel_price_growth`; an offer curve and the CO2 price have no path in the master). A battery's revenue and operating cost scale with its degraded power (\(\delta^k\)); its fixed O&M stays on its rated power, as the master charges it. No life extension is assumed: in the first year past its `life_time` (the first later year for a unit the master life-extended) the unit pays its decommissioning on the capacity it had, discounted to that year, and nothing after. In a stochastic master each scenario uses its own multipliers and discount rate.

### 9.3 Retirement


**Julia function**: `retire_units(input, units; decommission=true)`

A retired unit has no capacity at its bus for the whole horizon: no dispatch, no life extension, no fixed O&M and no end-of-life decommissioning. It pays its decommissioning cost once, in the first year, on its (degraded) capacity then, as a unit retiring at the end of its life does (\(C^{dec}_y\), OBJ-3b; `npv_retired_units` of the master input). The master is then solved again from scratch, so the same mechanism works for every solver.

In the run, the retired generators have no capacity in the dispatch from the first year on (the master's cumulative capacity is 0), and the retired batteries no power or energy at their node. The results file lists them in the `npv_retirements` group ([HDF5 Output Schema](../reference/hdf5-output-schema.md)), and the retired generators count in the yearly `retirement_gen_{g}` attributes the dashboard's retirement chart reads.

### 9.4 Result


`solve_with_npv_iteration` (Julia API; `solver = :benders` for Benders) returns an `NPVIterationResult` with the number of master solves, whether the last one left no unit below the threshold, the final `MasterProblemResult`, the retired units (`UnitNPV` records) and, per solve, the NPV of every unit checked. A result extracted with `extract_master_solution(model, vars, input; unit_operation = true)` (or by `run_benders_decomposition(...; record_unit_operation = true)`) holds the units' operation (`unit_operation`) that `calculate_unit_npv` needs.

---


## 10. Multi-System Planning


For planning across several interconnected systems (e.g. countries or regions), the runner merges all systems listed in `meta_network.systems` into one system before building the master (`Orchestrator._merge_systems` in `runner.py`). Per-node arrays are padded so that each system's units sit on its own nodes, and the inter-system links (`meta_network.systems_links`) are added to the merged network as transmission lines with an investment cost and limit of their own (§7.3). The merged system is then solved by the single master described above: one set of investment variables, one objective and one discount rate, with the RE targets of §7.5 set per system (`system_node_ranges`: its range of buses and the buses of its development zones, which come after every system's). The operational dispatch runs on the same merged network.

---


## 11. Stochastic Extension


**Julia function**: `create_stochastic_master_problem(input::StochasticMasterInput)`

The stochastic formulation extends the deterministic Master Problem to handle uncertainty through scenario-based optimization.

### 11.1 Scenario Definition


Each scenario \(\omega\) has:

- A probability weight \(\pi_\omega\) where \(\sum_\omega \pi_\omega = 1\)
- A set of multipliers (`ScenarioMultipliers`) that scale costs and parameters:

| Multiplier | Description |
|------------|-------------|
| `invest_cost_renewables` | Scales RE technology investment costs |
| `invest_cost_conventional` | Scales conventional technology investment costs |
| `invest_cost_storage` | Scales battery technology investment costs (power and energy) |
| `bat_invest_cost_power`, `bat_invest_cost_capacity` | Scale the battery power and energy costs, on top of `invest_cost_storage` |
| `invest_cost_transmission` | Scales transmission investment costs |
| `gen_decommissioning_cost`, `bat_decommissioning_cost` | Scale the decommissioning costs of existing generators and batteries |
| `fuel_cost` | Scales fuel costs in the scenario's operation |
| `fuel_price_growth` | Extra annual fuel price escalation in the scenario's operation |
| `gen_fixed_cost` | Scales the fixed O&M (\$/MW/year, OBJ-3c) of generators, technologies, batteries and battery technologies |
| `maintenance_cost` | Scales maintenance costs in the scenario's operation |
| `carbon_price` | Scales the CO2 cost in the scenario's operation |
| `penalty_loss_of_load`, `penalty_loss_of_reserve`, `penalty_curtailment`, `penalty_fre_penetration` | Scale the loss-of-load (incl. sectoral), reserve-shortfall, curtailment and RE-shortfall penalties in the scenario's operation |
| `penalty_co2_budget_violation` | Scales the CO2 budget violation penalty (§8.3.11) |
| `bat_maintenance_cost` | Scales battery and battery-technology maintenance, on top of `maintenance_cost` |
| `gen_start_up_cost` | Scales generator start-up costs (§8.3.10) |
| `converter_invest_cost`, `converter_variable_cost` | Scale the converter investment (OBJ-3a) and variable (OBJ-6a) costs |
| `transmission_cost_per_mw_km` | Scales the flow cost of inter-system links (§8.3.9) |
| `demand_growth` | Annual demand factor of the scenario's operation (demand × factor^(y−1)) |
| `discount_rate` | Scenario-specific discount rate adjustment |
| `fuel_import_cost`, `fuel_transport_cost`, `fuel_storage_invest_cost`, `penalty_loss_of_fuel_supply`, `electrolyzer_invest_cost`, `electrolyzer_fixed_cost`, `electrolyzer_variable_cost`, `electrolyzer_water_cost` | Scale the costs of the fuel block (§8.3.12); they need primary energy on |

See [Stochastic Programming](stochastic-programming.md#22-scenario-multipliers) for the legacy keys the loader translates.

### 11.2 Two-Stage Structure


**First stage (here-and-now)**: Investment and life-extension decisions (\(I^{tech}\), \(I^{bat,P}\), \(I^{bat,E}\), \(I^{tr}\), \(X\)) are common across all scenarios. Each scenario values them with its own investment-cost multipliers.

**Second stage (wait-and-see)**: Each scenario has its own representative-day dispatch, built on its own demand and operating costs by `scenario_master_input()`.

### 11.3 Stochastic Objective


**Julia function**: `build_stochastic_objective!(model, vars, input, scenarios, scenario_costs)`

\[
\min \; Z^{stoch} = \sum_{\omega} \pi_\omega \Big[ C^{inv}_{\omega} + \sum_{y=1}^{Y} \frac{C^{asset}_{y,\omega} + C^{op}_{y,\omega}}{(1+r_\omega)^{y-1}} \Big] + C^{slack} \tag{STOCH-1}
\]

where \(r_\omega = r \cdot m^{discount}_\omega\) is the scenario-adjusted discount rate, \(C^{inv}_{\omega}\) the investment annuities of OBJ-2 with the scenario's investment-cost multipliers and its rate \(r_\omega\) (in the CRF and the discounting), \(C^{asset}_{y,\omega}\) the life-extension and decommissioning cost (decommissioning scaled by the scenario's multipliers), and \(C^{op}_{y,\omega}\) the operational cost of the scenario's own dispatch, its RE-target shortfall (RE-2, per scenario) included. The budget and adequacy slacks \(C^{slack}\) are first-stage, at the base rate. See [Stochastic Programming](stochastic-programming.md).

---


## 11b. Benders Decomposition


**Julia files**: `benders.jl` (entry point `run_benders_decomposition`) and `benders_processes.jl`. Selected with `master_problem.solver_method: benders`; the default is `monolithic`.

Instead of one LP with all the modelled days embedded, Benders solves an investment master and one operating subproblem per modelled day of each year (representative and critical), linked by optimality cuts. It reaches the monolithic optimum: the master has the investment constraints and costs of the monolithic master, and each subproblem is the monolithic master's block of that day, built by the same functions. The day subproblems do not depend on one another, so they are solved at the same time in several processes (`master_problem.benders_processes`). The loop is the regularised Benders decomposition published for GenX and MacroEnergySolvers.jl ([Pecci and Jenkins 2025](https://arxiv.org/abs/2403.02559), [Jacobson et al. 2024](https://arxiv.org/abs/2302.10037)): subproblems of one period each, built once and feasible at every plan, one cut per subproblem and iteration, budgeting variables in the master for the constraints that couple the subproblems, and subproblems solved at a point inside a level set of the master.

**Master** (`create_benders_master`): the variables and constraints of §3, §6.5 and §7 (TECH, CUM-5, BUD, RET, CAP) without representative days, plus one recourse variable \(\theta_{y,d} \geq 0\) per day \(d\) of year \(y\) (`theta_y{y}_d{d}`, in \$) that estimates that day's operating cost scaled to the year, and the days' shares of the annual rows (below):

\[
\min \; C^{inv} + \sum_{y} \frac{C^{asset}_y + \sum_{d} \theta_{y,d}}{(1+r)^{y-1}} + C^{slack} \tag{BEN-1}
\]

\(C^{inv}\) (the annuities of OBJ-2), \(C^{asset}_y\) (`build_annual_asset_cost`: life extension, decommissioning, the fixed cost of the converter capacity built and of the batteries in service, and the electrolyzers' fixed cost) and \(C^{slack}\) (OBJ-7) are the monolithic master's. The capacity in service each year is held by the state variables of §6.5 (CUM-5), which are what the subproblems read. The master has no constraint of its own linking investment to operation: the cuts carry the value of every capacity. With a growth cap it also holds each year's renewable generation over demand \(\rho_{\sigma,y}\) (below).

**Subproblems** (`create_benders_day_subproblem`): one LP per day of each year, the day's block of the monolithic master in a model of its own, built by the function that builds it there (`add_year_days!`: the day's operation of §8.3 at the year's fuel prices, with the converters, the link flow cost, the LP start-ups, the candidates' curtailment cost, the full loss-of-load penalty and the fuel block), scaled by the days of the year the day stands for. Storage, reservoirs and the fuel block close their balance within the day, as in the monolithic master, so only the year's annual rows join two days of a year.

What a subproblem reads of the master is a **copy variable**, named `copy_` and the master variable's name and fixed at each solve to the plan's value: the year's capacity states (CUM-5: candidate technologies and battery technologies per site, corridors, reservoirs, converters, fuel storage, transport and electrolyzers), the life-extended MW of the existing generators and batteries, with a growth cap \(\rho\) of the year and of the year before, and the day's shares of the annual rows. A subproblem is so the monolithic master's day by construction and not a second formulation of it: what the monolithic master models, Benders models. The objective is the day's operating cost, scaled to the year and not discounted (the master discounts \(\theta_{y,d}\)).

**Annual rows and day shares** (`add_benders_day_shares!`): each annual row of the monolithic master is a sum over the year's days. A day subproblem holds its own day's part of the row plus a share, a master variable, and the master holds the shares of a year's days together, so that the rows of the days add up to the annual row whatever the shares are. They are the budgeting variables of GenX's decomposition. With \(b\) the shares (GWh/year) of a year of more than one day:

| Annual row | Row of day \(d\) | Shares |
|-----------|------------------|--------|
| RE target or floor, RE-2 (`re_target_s{σ}_y{y}`) | \(E^{RE}_{\sigma,y,d} + s^{re}_{\sigma,y,d} + b^{re}_{\sigma,y,d} \geq k_{\sigma,y}\, (G_{\sigma,y,d} + I_{\sigma,y,d})\) | `day_share_re_target_s{σ}_y{y}_d{d}`, free, \(\sum_d b^{re} = 0\) |
| Growth cap, RE-3b (`re_max_increment_s{σ}_y{y}`) | \(E^{RE}_{\sigma,y,d} - s^{grow}_{\sigma,y,d} \leq (\rho_{\sigma,y-1} + \Delta\rho^{max})\, D_{\sigma,y,d} + b^{cap}_{\sigma,y,d}\) (year 1: \(\rho^0_\sigma\)) | `day_share_re_cap_…`, free, \(\sum_d b^{cap} = 0\) |
| RE share across years, BEN-RE (`re_share_s{σ}_y{y}`) | \(E^{RE}_{\sigma,y,d} + u_{\sigma,y,d} + b^{\rho}_{\sigma,y,d} \geq \rho_{\sigma,y}\, D_{\sigma,y,d}\) | `day_share_re_share_…`, free, \(\sum_d b^{\rho} = 0\) |
| Curtailment limit, CURT-1 (`max_curtailment_s{σ}_y{y}`) | the day's curtailment \(\leq \bar{\kappa}\) × the day's renewable output + the day's part of RE-3c + \(Z_{\sigma,y,d} + b^{cu}_{\sigma,y,d}\) | `day_share_curtailment_…`, free, \(\sum_d b^{cu} = 0\) |
| CO2 budget, CO2-1 (`co2_budget_y{y}_{group}`) | the day's emissions \(\leq f_{g,y,d} \times\) budget + violation | `day_share_co2_{group}_y{y}_d{d}` \(\geq 0\), \(\sum_d f = 1\) |

The sum rows are `day_share_{row}_s{σ}_y{y}` and `day_share_co2_{group}_y{y}`. An RE row is shared among the days in which the system has demand; the curtailment limit among all the days of a system that has a limit (\(\bar{\kappa} < 1\)) and renewables. The slacks of the day rows (\(s^{re}\), \(s^{grow}\), \(u\), \(Z\), the CO2 violation) have the prices of the annual rows' slacks, so a day gains nothing from a share its own row cannot use, and the energy shares need no bounds. A year with a single day has no shares: its day holds the annual rows as they are.

A subproblem is feasible at every plan and every share. What a plan cannot meet is priced, as in the monolithic master: load shed, reserve and inertia shortfall, RE target shortfall, renewable energy above the growth cap, CO2 above the budget and curtailment above the annual limit. Every plan therefore gives each day a cost and an optimality cut, and there are no feasibility cuts. The models are built once; each solve fixes the copies, sends the model to a new solver instance and frees it once the solution is read, so between two iterations no day keeps a solved LP in the solver's memory.

**RE share across years** (growth cap only): the cap of year \(y\) is measured from the renewable generation of year \(y-1\), which other subproblems produce. The master holds it over the demand as \(\rho_{\sigma,y-1}\) (`re_energy_ratio_s{σ}_y{y}`, for every year but the last with demand; the others are fixed to 0), and the days of year \(y-1\) must reach it together:

\[
E^{RE}_{\sigma,y-1} + u_{\sigma,y-1} \geq \rho_{\sigma,y-1} \, D_{\sigma,y-1} \tag{BEN-RE}
\]

(`re_share_s{σ}_y{y}`, \(u\) = `re_share_short_s{σ}_y{y}` at `re_cap_penalty`). A \(\rho\) above the actual one pays at least as much per MWh as the room it gives the next year's cap is worth (renewable energy above the cap costs `re_cap_penalty` itself), so at the optimum \(\rho\) is at most the actual share and the cap is never looser than RE-3b: both have the same optimum.

**Cuts** (`benders_subproblem_cut`): with \(Q_{y,d}\) the cost of day \(d\) of year \(y\) at the values \(\hat{x}\) its copies are fixed to and \(\pi_c\) the reduced cost of copy \(c\) (the day's marginal cost of the master variable \(x_c\) it stands for),

\[
\theta_{y,d} \geq Q_{y,d} + \sum_{c} \pi_c \, (x_c - \hat{x}_c) \tag{BEN-CUT}
\]

(`benders_cut_y{y}_d{d}_iter{k}`), one per day and iteration. The day's cost is a convex function of the copies, so the cut holds at every plan. Cuts are never removed. A cut of more than 10⁶ \$ is written in a larger unit (`benders_row_unit`), which keeps the rounding of its row below the solver's feasibility tolerance.

**Battery floor** (`benders_copy_floor`): the subproblems see at least \(10^{-4}\) MW (`BENDERS_BATTERY_FLOOR`) of each battery technology, with that times its minimum duration (at least 1 h) of energy, at every site where one can be built. With no battery at a site, its charge, discharge and level are all fixed at 0 and the price of its stored energy is free, so the solver may value a MW of power alone at VOLL in every step: a valid but useless cut. A sliver of battery lets the level move and the duals price power and energy as a battery can use them; it never raises a day's cost and lowers it by at most the value of its tiny energy, so the upper bound and the reported operating cost may be below the plan's own by that much (under 10⁻⁷ relative in the tests).

**Loop and regularisation**: each iteration solves the master, whose objective is the lower bound, then every day at one point, which gives an upper bound (the first-stage cost of the point plus the discounted costs of the days) and one cut per day. The first iteration solves the days at the master's plan. From then on they are solved at a point inside the level set of the master (`benders_level_point!`): the plans that meet its rows and cuts and that it prices at no more than

\[
LB + \gamma \, (UB - LB), \qquad \gamma = 0.5 \tag{BEN-LEVEL}
\]

(`BENDERS_LEVEL`, row `benders_level`), found by solving the master with that row and no objective by an interior point without crossover (HiGHS: IPX; Gurobi: barrier; another solver's own method otherwise), which ends inside the set and not at a vertex of it. A master plan is a vertex of the cuts found so far, and those of successive iterations swing from building far too little to far too much where one cut promises the most; a point inside the level set is near every plan that may still be optimal. A cut is valid at any point and an upper bound is the cost of the point solved, so the method stays exact. With integer master variables, and when the level solve gives no point, the days are solved at the master's plan.

The loop stops when the relative gap \((UB - LB)/|UB|\) is below `benders_tolerance` (default 10⁻⁴) or after `benders_max_iterations` (default 50). When the gap closes at a point inside the level set, the master's plan is solved once more and returned instead if it is within the tolerance too. An upper bound slightly below the lower one also ends the loop: a point inside the level set meets the master's rows to the solver's tolerance only. Either way, the plan returned is that of the iteration with the best upper bound, with that iteration's operating costs. When that iteration solved a point inside the level set, the master is solved once more with what the days read of it (the capacity states, life extensions and \(\rho\)) fixed to the point, which gives the rest of the plan, the day shares included, at its least cost; the reported objective is what that plan costs. A run that stops at `benders_max_iterations` ends with status `ITERATION_LIMIT` and a warning with its cost, bound and gap. With a growth cap, a run stopped before converging may report a cost that includes \(u\) (a share the master asked for above the actual one). What the returned plan curtails above an annual limit, its days added up, is warned about as for the monolithic master.

**Processes** (`benders_days_in_processes`): with `benders_processes: 1` the run's own process holds every day subproblem and solves one after another. With a larger number, that many worker processes are started on the same machine (Julia's `Distributed`), at most one per day subproblem; with `0` (the default), as many as the machine has CPU threads. The days are dealt out among them in turn. Each process loads ESFEX and the solver, reads the master's input from a temporary file, builds the master (so that a master variable has the same index in every process) and its own days, and then answers each plan with its days' costs and cuts; the master stays in the run's process. The processes end with the run, also when it fails; if one of them ends on its own, the run stops with an error that names it. What a process logs goes to the run's log. The result does not depend on the number of processes: the same days are solved at the same plans.

Each process holds the Julia runtime, ESFEX and its share of the day subproblems in memory, so the memory in use grows with the number of processes. Starting the processes and loading ESFEX in each takes over a minute before the first iteration (about 80 s with two or three processes on the test cases), so a small case is solved sooner with `benders_processes: 1`.

**Solves**: the master and the subproblems use the configured solver (`solver.name`) with the options of the master solves (`solver.options` and, over them, `master_problem.solver_options`); HiGHS solves a subproblem single-threaded and with its presolve, unless those options set `threads` or `presolve`; another solver uses `solver.threads` threads for each subproblem, in each process. The interior point without crossover that ESFEX chooses for a HiGHS monolithic master is not applied to them: they keep HiGHS's own choice of method. A solve that ends without an optimum (`retry_worthy`) is tried once more, as a monolithic master and a dispatch window are: the master with the solver's `NUMERICAL_RETRY_PARAMS`, a subproblem with `BENDERS_RETRY_PARAMS` (HiGHS: its serial dual simplex from scratch on a scaled objective), and with quadratic line losses each solve of their successive linearisation. A day that still does not solve gives the iteration no upper bound and no cut for that day, with a warning.

Each iteration logs its bounds and the operating cost by term (generators, load shed, RE target shortfall, renewable generation below the master's, curtailment above the limit, …). At DEBUG it also logs each year's \(\theta\), cost and terms, what the master builds each year (MW per technology, the capital spent against the budget and its slack, the RE shares) and the seconds the master, the level solve and the days took. With `ESFEX_BENDERS_DEBUG_LP=1`, a master or subproblem that fails to solve in the first five iterations is written as an LP file to the run's `logs` folder (`benders_master_failed_iter{k}.lp`, `benders_sp_failed_y{y}_d{d}_iter{k}.lp`).

**What Benders does not model**: stochastic scenarios (they are ignored with a warning). With construction times (`lead_time`, units with an `in_service_year` after the first year), `transmission_interfaces` or penalties that differ between systems, the run stops with an error that says so. With `use_tsam`, user investment constraints (`custom_constraints` with `target: investment`), `budget_scope: total` or alternative plans (`mga.enabled`), the runner solves the monolithic master instead, with the monolithic master's solver method, and logs a warning saying why. Benders always uses the days of the monolithic master, the same days of the year for every year: the representative days of §8.1 and the critical days of §8.1b, each with the days of the year it stands for; its master holds the storage firm credit of CAP-5.

---

## 12. Solution Extraction


**Julia function**: `extract_master_solution(model, vars, input)`

After optimization, the following quantities are extracted into a `MasterProblemResult`:

| Output | Description |
|--------|-------------|
| `tech_investment[y][k]` | Technology investment per period-start year and bus (MW): each site's build on its buses by their shares (§3.1) |
| `bat_tech_power_investment[y][k]`, `bat_tech_capacity_investment[y][k]` | Battery-technology investment per bus (MW, MWh), laid out the same way |
| `transfer_investment[y][(i,j)]` | Transmission investment of the corridor between buses `i < j` (MW) |
| `gen_life_extension[y][g]`, `bat_life_extension[y][b]` | Per node, the share of the existing unit in service: 1 within its original `life_time`; past it, the MW kept by life extension over the most it could keep (the degraded rated power; the degraded discharge power for a battery), 0 when it retires. A share, not MW: the capacity is in the cumulative capacities below. The retirement reports (`retirement_gen_{g}` in the HDF5 file, the log tables) are 1 − this share |
| `cumulative_gen_capacity`, `cumulative_bat_capacity`, `cumulative_bat_power` | Capacity of existing units per year (CUM-1, CUM-2) |
| `cumulative_tech_capacity`, `cumulative_bat_tech_power`, `cumulative_bat_tech_capacity` | Cumulative technology capacity per year (CUM-1b, CUM-3) |
| `re_demand_share_by_system` | Each system's renewable generation over its demand per year, \(\rho_{\sigma,y}\) (RE-2b), the share the growth cap is measured on; a myopic year's cap starts from the year before's |
| `re_penetration_by_year`, `re_penetration_by_system` | Achieved RE share \(E^{RE}_{\sigma,y}/(G_{\sigma,y} + I_{\sigma,y})\) (RE-2) per year, all systems together, and per system; the expected value over the scenarios in a stochastic master, the subproblems' in Benders. It was the credited ratio \(\rho\) |
| `annuity_cost_by_year` | Investment annuities paid in each year (\$, undiscounted, base costs and discount rate): what OBJ-2 charges before discounting |
| `annuity_streams` | The annuity streams behind `annuity_cost_by_year`: (build year, life, annuity per year), summed over the builds of a year with the same life; each is paid in its `annuity_years`. The myopic runner adds the streams of earlier years' builds to each year's reported cost |
| `total_investment_by_year`, `total_operational_cost_by_year` | Investment (undiscounted overnight cost of every build of the year: technologies, battery technologies, transmission, converters, reservoirs, fuel storage, routes and electrolyzers; what the budget limits, not what the objective charges) and operating cost per year (\$, undiscounted: the representative days or TSAM periods scaled to the year, CO2-budget violations and the RE-target shortfall included; the expected value over the scenarios in a stochastic master; the subproblems' cost in Benders). The annual cost of the assets in service (fixed O&M, life extension, decommissioning) is in neither |
| `reservoir_investment` | Reservoir storage investment |

The runner turns the cumulative technology capacity into virtual generators and batteries for the operational dispatch (§16.3).

---


## 13. Infeasibility Diagnostics


**Julia function**: `diagnose_infeasibility(model, vars, input)`

If the model solves successfully but with non-zero slack, the diagnostics report which constraints required relaxation:

| Slack Variable | Indicates |
|----------------|-----------|
| \(s^{re}_{\sigma,y} > 0\) | MWh of renewable energy missing from system \(\sigma\)'s target in year \(y\) (`re_target_s{σ}_y{y}`) |
| \(s^{grow}_{\sigma,y} > 0\) | MWh of renewable energy above system \(\sigma\)'s growth cap in year \(y\) (`re_max_increment_s{σ}_y{y}`) that could not be curtailed (RE-3c covers the existing variable renewables) |
| \(s^{bud}_y > 0\) | Investment budget exceeded in year \(y\) |
| \(s^{cap}_{y,n} > 0\) | Capacity inadequacy at node \(n\) in year \(y\) |

---


## 14. Implementation Summary

### Function Call Graph

```
create_master_problem(input)
  |-- calculate_target_ratios(input)             # RE-1
  |-- build_master_variables!(model, input)       # All variables (Sec. 3)
  |-- add_investment_constraints!()               # TECH-1 to TECH-6
  |-- add_budget_constraints!()                   # BUD-1 (BUD-2 after the days with budget_scope: total)
  |-- add_retirement_cascade_constraints!()       # RET-2
  |-- add_capacity_adequacy_constraints!()        # CAP-1, CAP-3
  |-- add_representative_days_validation!()       # Sec. 8 (or add_tsam_periods_validation!)
  |     |-- master_rep_days()                     # Sec. 8.1 (the same days every year)
  |     |-- re_cap_exemption()                    # RE-3c
  |     |-- create_day_ps_vars!()                 # Sec. 8.2
  |     |-- add_day_operational_constraints!()    # Sec. 8.3
  |     |-- calculate_day_operational_cost_tsam() # OBJ-5, SCALE-1
  |     +-- add_re_target_constraints!()          # RE-2, RE-3 (once per year)
  |           +-- add_re_growth_cap!()            # RE-3b
  |-- define_re_share!()                          # RE-2b
  |-- apply_user_constraints!()                   # custom constraints
  +-- build_master_objective!()                   # OBJ-1
        |-- build_investment_cost_expression()    # OBJ-2 (annuities)
        +-- master_slack_cost()                   # OBJ-7

solve_with_npv_iteration(input)                  # Sec. 9 (the runner: MasterProblemAdapter.solve)
  +-- loop:
        |-- create_master_problem(); optimize!()  # or run_benders_decomposition()
        |-- extract_master_solution(...; unit_operation = true)
        |-- unit_npvs()                           # NPV-1, NPV-2
        +-- retire_units()                        # Sec. 9.3
```

---


## 15. MGA/SPORES: Near-Optimal Alternative Exploration


**Julia file**: `mga.jl`

MGA (Modeling to Generate Alternatives) [**[8]**](../reference/bibliography.md#ref8) and SPORES (Spatially-explicit Practically Optimal REsultS, Lombardi et al. 2020 [**[7]**](../reference/bibliography.md#ref7)) explore the space of near-optimal investment plans. In energy planning, multiple investment configurations can have similar total costs but very different compositions (e.g., more wind vs. more solar, distributed vs. centralized storage). These diverse alternatives inform policy decisions.

ESFEX implements **both methods** as distinct paths through the same machinery:

- **MGA** (\(\S 15.2\)–\(\S 15.8\)): the Hop-Skip-Jump (HSJ) loop of DeCarolis [**[8]**](../reference/bibliography.md#ref8), after Brill et al. [**[113]**](../reference/bibliography.md#ref113). One objective is applied \(K\) times: each alternative minimises the builds weighted by the number of earlier plans that used them.
- **SPORES** (\(\S 15.9\)–\(\S 15.14\)): a list of objectives solved in turn under the shared cost-slack constraint. `capacity_scores` is the SPORES loop of Lombardi et al. [**[7]**](../reference/bibliography.md#ref7), [**[111]**](../reference/bibliography.md#ref111): `num_alternatives` alternatives, each minimising the builds weighted by scores computed from the plans before it. `min_total_build` and `hsj_diversity` give one alternative each.

Both share the near-optimal constraint \(Z \leq (1+\varepsilon) C^*\) and the per-alternative cost recovery; only the objective family differs.

### 15.1 Algorithm


```
1. Solve cost-optimal Master Problem → C*, x*₀
2. Add near-optimal constraint: total_cost ≤ (1 + ε) × C*
3. For k = 1, ..., K:
   a. Weigh each investment variable by the number of plans in
      {x*₀, ..., x*_{k-1}} that used it
   b. Set the objective: minimise the weighted builds
   c. Solve → x*_k
```

**Key property**: The objective is linear -- no binary variables are introduced.

### 15.2 Near-Optimal Constraint


After obtaining the cost-optimal solution with cost \(C^*\), a single constraint is added:

\[
Z \leq (1 + \varepsilon) \cdot C^* \tag{MGA-1}
\]

where \(\varepsilon\) is the `slack_fraction` (e.g., 0.05 for 5% cost increase).

### 15.3 HSJ Weights


**Julia functions**: `hsj_elements(spores_elements(vars, input))`, `hsj_weights(history, investment_threshold)`

HSJ weighs the decision variables one by one, each by the number of earlier solutions in which it held a non-zero value (DeCarolis [**[8]**](../reference/bibliography.md#ref8), after Brill et al. [**[113]**](../reference/bibliography.md#ref113)). In ESFEX a variable \(i \in \mathcal{V}\) is the build of one investment period (§3.1) at one site of a candidate technology (MW), at one site of a battery technology (power, MW), or on one transmission corridor (MW). Existing units and battery energy (MWh) are not variables of the objective.

With \(x^{(0)}\) the cost-optimal plan and \(x^{(1)}, \ldots, x^{(k-1)}\) the alternatives found before alternative \(k\), a plan \(a\) used variable \(i\) when it built more than the threshold \(\tau\):

\[
u^{(a)}_i = \begin{cases} 1 & x^{(a)}_i > \tau \\ 0 & \text{otherwise} \end{cases} \tag{MGA-2}
\]

\[
w^{(k)}_i = \sum_{a=0}^{k-1} u^{(a)}_i \tag{MGA-3}
\]

where \(\tau\) is the `investment_threshold` (MW, default 0.1). A variable that no earlier plan used has weight 0 and costs the objective nothing; one that every earlier plan used has weight \(k\).

### 15.4 Diversity Objective


**Julia function**: `set_capacity_scores_objective!(model, elements, weights)`

The objective of alternative \(k\) replaces the cost objective:

\[
\min \sum_{i \in \mathcal{V}} w^{(k)}_i \, x_i \tag{MGA-4}
\]

The builds are in MW and are not divided by their limits. Variables with weight 0 are left out of the objective. Minimising (MGA-4) looks for a plan within the cost slack that builds as little as it can of what the earlier plans built.

**Scale given to the solver.** The solver gets the objective in the dollars of the cost slack (`set_alternative_objective!`), in a model whose costs and near-optimal bound are in \$: (MGA-4) multiplied by \(\varepsilon C^* / D\), where \(D = \sum_i w^{(k)}_i \bar{I}_i\) over the variables with a finite build limit \(\bar{I}_i\) is the largest value the objective can reach (every weighted build at its limit). The factor changes neither the feasible plans nor which of them is optimal. The diversity reported for an alternative (`diversity_objective`) is (MGA-4) of the alternative's own plan, as written: MW times weight (`alternative_objective_value`). The SPORES objectives of § 15.10–§ 15.11 are set the same way, each with its own \(D\). The near-optimal bound (MGA-1) stays in \$: divided by its right-hand side, its smallest coefficients fall under the 1e-9 below which HiGHS drops a matrix entry.

### 15.5 Cost Evaluation


After solving with the diversity objective, the actual system cost is recovered by evaluating the original cost expression:

\[
C_k = \text{value}(Z_{\text{original}}) \tag{MGA-5}
\]

Note: `objective_value(model)` returns the diversity objective times the factor of § 15.4, not the cost. The cost is obtained via `value(total_cost_expr)` where `total_cost_expr` was saved before modifying the objective.

### 15.6 Computational Cost


For \(K\) alternatives:

- **Solves**: \(K + 1\) (1 cost-optimal + \(K\) diversity)
- **Time**: Approximately \((K+1) \times T_{\text{master}}\)
- **Memory**: The JuMP model is reused; only the objective changes and one constraint is added
- **LP size**: Unchanged from the base Master Problem
- **LP method**: with HiGHS and no LP method in the configuration, the cost-optimal plan is solved by interior point and the alternatives by HiGHS's dual simplex (`use_alternative_method!`). An alternative's objective weighs a few builds and leaves the operation without cost, and HiGHS's interior points stall on it. On one master (2 years, 2 % slack), HiPO and then IPX ended "no progress" in 5 of the 6 alternatives of a SPORES and an MGA run, at a feasible point 15 % above the optimum. The dual simplex solved all six, in about 4 minutes each. Gurobi's barrier solves the same LP in 9 s, and with Gurobi the alternatives keep it. A method set in the configuration is kept for the alternatives too.

### 15.7 Function Call Graph


```
run_mga_spores(input)
  |-- create_master_problem(input)        # Build base model
  |-- optimize!(model)                    # Step 0: cost-optimal
  |-- objective_function(model)           # Save cost expression
  |-- extract_master_solution(...)        # Alternative 0
  |-- @constraint(cost ≤ (1+ε)×C*)       # Near-optimal bound
  |-- hsj_elements(spores_elements(...))  # One element per investment variable
  |-- history = [spores_capacities(...)] # What the cost-optimal plan built
  +-- loop k = 1..K:
        |-- hsj_weights(history, τ)       # MGA-2, MGA-3
        |-- set_capacity_scores_objective!()  # MGA-4 (replaces obj)
        |-- optimize!(model)              # Diversity solve
        |-- value(total_cost_expr)        # MGA-5 (actual cost)
        |-- extract_master_solution(...)  # Alternative k
        +-- push!(history, spores_capacities(...))
```

**Alternatives the solver does not solve.** An alternative whose solve does not end optimal is left out with a warning. The MGA loop stops there, since each alternative builds on the ones before it; so does the SPORES scores' loop (§ 15.11), whose next scores need the plan, as in Calliope. The unsolved alternative is listed in the failures with the status of its solve, and each alternative of the loop after it as `capacity_scores: not attempted after SPORE n`. A SPORES sweep then goes on with its next objective. The results record how many alternatives were asked for and which were not solved (`/mga/@requested_alternatives`, `/mga/@failures`). A run that asked for alternatives and got none is aborted after writing the cost-optimal plan: `esfex run` reports which alternative failed, with the status of its solve, and exits with a non-zero code.

### 15.8 Configuration


| Parameter | Default | Description |
|-----------|---------|-------------|
| `mga.enabled` | `false` | Enable MGA / SPORES |
| `mga.method` | `"mga"` | Generation method: `"mga"` (HSJ loop, \(\S 15.2\)–\(\S 15.7\)) or `"spores"` (per-objective sweep, \(\S 15.9\)–\(\S 15.14\)) |
| `mga.num_alternatives` | 10 | Number of alternatives \(K\) besides the cost-optimal plan: of the MGA loop, or of the SPORES scores' loop (objective `capacity_scores`, § 15.11) |
| `mga.slack_fraction` | 0.05 | Near-optimal slack \(\varepsilon\) — shared by both methods |
| `mga.investment_threshold` | 0.1 MW | Threshold \(\tau\): the MW a plan builds for HSJ to count the build as used (MGA-2). Used by HSJ and by the SPORES `hsj_diversity` objective; ignored by the other SPORES objectives |
| `mga.objectives` | `[]` | SPORES objectives, solved in the order listed (list of [`SporesObjective`](../api/config-schema.md#sporesobjective)). **Required when `method = "spores"`**; refused under MGA |
| `mga.scoring_algorithm` | `"evolving_average"` | Scores of the SPORES objective `capacity_scores`: `"evolving_average"` (SPORES-3) or `"relative_deployment"` (SPORES-4) |

---

## 15. (continued) SPORES: per-objective alternative generation

### 15.9 Overview


**Julia entry point**: `run_spores(input; objectives, spores_number, scoring_algorithm, slack_fraction, …)`

SPORES solves the objectives listed in `objectives`, in the order listed, under the same cost-slack constraint \(Z \leq (1+\varepsilon) C^*\). Three objectives are available:

| Symbol | Sense | Alternatives | Section |
|--------|-------|--------------|---------|
| `:capacity_scores` | \(\min\) | `num_alternatives` | § 15.11 (SPORES of Lombardi et al. [**[7]**](../reference/bibliography.md#ref7), [**[111]**](../reference/bibliography.md#ref111)) |
| `:min_total_build` | \(\min\) | 1 | § 15.10 |
| `:hsj_diversity` | \(\min\) | 1 | § 15.3–§ 15.4 (same as MGA, weighted by every plan before it) |

All objectives are linear and add no variables or constraints to the master. The number of alternatives asked for (`/mga/@requested_alternatives`) is `num_alternatives` for `capacity_scores` plus one for each other objective. Every alternative, of either method, reports the equity of its builds (§ 15.12).

### 15.10 Minimum total build objective


**Julia function**: `set_min_build_objective!(model, vars, input)`

Selects the *smallest* near-optimal portfolio. Useful when the cost slack admits a deployment-light plan that meets the same demand and renewable-energy targets:

\[
\min \sum_{y,t,n} I^{tech}_{y,t,n} + \sum_{y,b,n} I^{bat,P}_{y,b,n} + \sum_{y,(i,j)} I^{tr}_{y,(i,j)} \tag{SPORES-1}
\]

where the investment-period gating of §3.1 still applies (the sums only run over the period-start years \(y_{\mathrm{idx}} \in \{1, 1+y_{pp}, 1+2 y_{pp}, \ldots\}\)). Battery *energy* investments are deliberately excluded from the MW sum because the units (MWh vs MW) do not combine cleanly; the energy variable is implicitly constrained through the per-tech duration limit.

### 15.11 SPORES scores objective


**Julia functions**: `spores_elements(vars, input)`, `spores_capacities(elements)`, `spores_scores(history, elements, scoring, old_scores; threshold = 0.1)`, `set_capacity_scores_objective!(model, elements, scores)`

The objective `capacity_scores` is SPORES as Lombardi, Pickering, Colombo and Pfenninger define it [**[7]**](../reference/bibliography.md#ref7) and Lombardi, Pickering and Pfenninger refine it [**[111]**](../reference/bibliography.md#ref111), computed as Calliope 0.7 does (`Model._spores_update_model`) [**[15]**](../reference/bibliography.md#ref15). It gives `num_alternatives` alternatives in a loop. Each alternative minimises every build weighted by a score, and the scores of the next alternative are computed from the plans before it.

**Elements.** An element \(k \in \mathcal{K}\) is one place where the master can build (`SporesElement`): each site of each candidate technology (MW), each site of each battery technology (power, MW) and each transmission corridor (MW). Existing units are no decision of the master and are not scored. \(I_{k,y}\) is the element's investment variable of the investment period that starts in year \(y \in \mathcal{Y}_s\), the period-start years of §3.1. The element's capacity over the horizon and its limit are:

\[
x_k = \sum_{y \in \mathcal{Y}_s} I_{k,y}, \qquad \bar{I}_k = \text{the site's build limit (a corridor: its investment bound)}
\]

**Objective.** With the score \(w_k \geq 0\) of each element:

\[
\min \sum_{k \in \mathcal{K}} w_k \sum_{y \in \mathcal{Y}_s} I_{k,y} \tag{SPORES-2}
\]

Elements with \(w_k = 0\) are left out of the objective. The solver gets (SPORES-2) times the factor of § 15.4, with \(D = \sum_k w_k \bar{I}_k\) over the elements with a finite limit. The value reported for the alternative (`diversity_objective`) is (SPORES-2) as written, in MW × score.

**Scores.** Let \(x^{(0)}\) be the capacities of the cost-optimal plan and \(x^{(1)}, \ldots, x^{(j-1)}\) those of the alternatives the loop has solved. Only the plans of the loop enter this history: alternatives of other objectives of the sweep do not. The scores \(w^{(j)}\) of alternative \(j\) start from \(w^{(0)}_k = 0\) and follow `scoring_algorithm`:

- **`evolving_average`** (default). With \(\bar{x}_k\) the mean capacity of element \(k\) over every plan of the history:

\[
\bar{x}_k = \frac{1}{j} \sum_{i=0}^{j-1} x^{(i)}_k, \qquad r_k = \frac{\left|\bar{x}_k - x^{(j-1)}_k\right|}{\bar{x}_k}, \qquad w^{(j)}_k = \begin{cases} 1 / \max(r_k,\, 0.001) & \bar{x}_k > 0 \\ 0 & \bar{x}_k = 0 \end{cases} \tag{SPORES-3}
\]

  The score replaces the previous one; it is not added to it. An element whose capacity stays close to its mean gets a large score, which pushes the next alternative to build less of it. When every \(r_k\) is 0, always the case for the first alternative, whose only earlier plan is the cost-optimal one, the scores are Calliope's integer scores instead: \(w^{(j)}_k = w^{(j-1)}_k + 1000\) where \(x^{(j-1)}_k > 0.1 \max_i x^{(j-1)}_i\), and \(w^{(j)}_k = w^{(j-1)}_k\) elsewhere. The relative change \(r_k\) is the quantity printed as Eq. 7 of [**[111]**](../reference/bibliography.md#ref111); ESFEX follows Calliope's code, which weights each element by its reciprocal.

- **`relative_deployment`**. Each alternative adds to an element's score the share of its limit the last plan built, where that share passes 0.1 ([**[7]**](../reference/bibliography.md#ref7), Eq. 2):

\[
w^{(j)}_k = w^{(j-1)}_k + \begin{cases} x^{(j-1)}_k / \bar{I}_k & x^{(j-1)}_k / \bar{I}_k > 0.1 \\ 0 & \text{otherwise} \end{cases} \tag{SPORES-4}
\]

  Every element needs a finite limit \(\bar{I}_k\); `spores_scores` raises an error otherwise.

**Unsolved alternatives.** The loop stops at the first alternative that does not end optimal, since the next scores need its plan, as in Calliope. The remaining alternatives of the loop are not attempted; each is listed in the failures as `capacity_scores: not attempted after SPORE n` (§ 15.7).

### 15.12 Equity of the alternatives


**Python function**: `esfex.runner.gini_coefficient(values, weights=None)`

Every alternative group of the results (`/mga/alternative_k`, and `/mga/systems/<name>/alternative_k` of a multi-system run, over that system's nodes and technologies) carries two Gini coefficients of the plan's builds: the MW of the candidate technologies and the power of the battery technologies, summed over the horizon. The equity of near-optimal alternatives is measured after the solve, as in Sasse and Trutnevyte [**[112]**](../reference/bibliography.md#ref112) and Neumann and Brown [**[38]**](../reference/bibliography.md#ref38); it is no objective of the master.

- **`gini_nodes`**: among the nodes, each weighted by its demand over the horizon (base and EV), as Sasse and Trutnevyte weight regions by their demand [**[112]**](../reference/bibliography.md#ref112). Equal weights when the run holds no demand per node.
- **`gini_technologies`**: among the candidate technologies and battery technologies, with equal weights.

The coefficient is read from the Lorenz curve. The units (nodes or technologies) are sorted by build per unit of weight (for nodes, MW per MWh of demand). With \(X_k\) the cumulative share of the weights and \(Y_k\) the cumulative share of the builds of the first \(k\) units (\(X_0 = Y_0 = 0\)):

\[
G = 1 - \sum_{k} \left(X_k - X_{k-1}\right)\left(Y_k + Y_{k-1}\right) \tag{SPORES-5}
\]

\(G = 0\) when every unit builds in proportion to its weight (every node in proportion to its demand); \(G = 1\) when all builds are at one unit without weight (a node without demand). The attribute is NaN when the plan builds nothing.

### 15.13 Objective selection


`run_spores` picks each objective itself. Before the cost-optimal solve it refuses any symbol other than `:capacity_scores`, `:min_total_build` and `:hsj_diversity` with an error that lists the three, and any `scoring_algorithm` other than `:evolving_average` and `:relative_deployment`. Then, for each entry of `objectives`:

- `:capacity_scores`: `spores_scores` and `set_capacity_scores_objective!` over the elements of § 15.11, `spores_number` times.
- `:min_total_build`: `set_min_build_objective!` (SPORES-1).
- `:hsj_diversity`: `set_capacity_scores_objective!` over the investment variables of § 15.3 (`hsj_elements`), with the weights `hsj_weights` of every plan before it: the cost-optimal plan and every alternative found so far, of any objective.

No objective adds variables or constraints to the master.

### 15.14 SPORES sweep loop


**Julia function**: `run_spores(input; objectives = [:capacity_scores], spores_number = 3, scoring_algorithm = :evolving_average, slack_fraction, use_representative_days, investment_threshold, custom_constraints)`

The Python adapter passes `spores_number = num_alternatives`.

```
run_spores(input, objectives = [:capacity_scores, :min_total_build])
  |-- create_master_problem(input)            # Build base model
  |-- optimize!(model)                        # Step 0: cost-optimal
  |-- objective_function(model)               # Save cost expression
  |-- extract_master_solution(...)            # Alt 0
  |-- spores_elements(vars, input)            # Elements of § 15.11
  |-- history = [spores_capacities(...)]      # Cost-optimal capacities
  |-- @constraint(cost ≤ (1+ε)×C*)           # Near-optimal envelope
  +-- for obj in objectives:
        |-- if obj == :capacity_scores
        |     +-- for n = 1..spores_number:
        |           |-- spores_scores(...)          # SPORES-3 or SPORES-4
        |           |-- set_capacity_scores_objective!(...)  # SPORES-2
        |           |-- optimize!(model)            # Stop the loop if not solved
        |           |-- value(total_cost_expr)      # MGA-5 (actual cost)
        |           |-- extract_master_solution(...)
        |           +-- push!(history, spores_capacities(...))
        +-- else
              |-- set_min_build_objective!(...)     # or HSJ weights, § 15.13
              |-- optimize!(model)                  # Solve under cost cap
              |-- value(total_cost_expr)            # MGA-5 (actual cost)
              +-- extract_master_solution(...)
```

A `:hsj_diversity` objective takes its weights (§ 15.3) from every plan solved before it, the cost-optimal one and the SPORES ones included. The result is an `MGAResult` whose `alternatives[1]` is the cost-optimal seed, `alternatives[2:end]` are the SPORES solutions, and `objective_labels[k]` carries the symbol that produced `alternatives[k+1]`.

### 15.15 When to use MGA vs SPORES


| Use case | Use MGA | Use SPORES |
|----------|---------|------------|
| "Show me K alternatives, surprise me" | ✅ | ✅ (`capacity_scores`) |
| "Show me the smallest near-optimal plan" | — | ✅ (`min_total_build`) |
| Move each alternative away from what the plans before it built, by how much they built | indirect (counts the plans that built more than \(\tau\)) | ✅ (`capacity_scores`) |
| Compare how evenly alternatives spread their builds over nodes and technologies | ✅ (`gini_*` attributes) | ✅ (`gini_*` attributes) |
| Cost cap is the only constraint | ✅ | ✅ |

Both loops minimise weighted builds; they differ in the weights. HSJ weighs each investment variable of each period by the number of earlier plans that built more than \(\tau\) of it (§ 15.3–§ 15.4). SPORES scores each site or corridor, over the horizon, by the capacity the plans before it built (§ 15.11).

---

### Solver Configuration

The Master Problem uses the solver selected in the `solver` section (HiGHS by default), with its thread count, time limit and gap. Since the formulation is a pure LP (all continuous variables, age-based retirement evaluated at construction time), the MIP gap setting has no effect; the solver uses simplex or interior point. With HiGHS and no LP method in the configuration, the monolithic master is solved by interior point on the augmented system, without crossover ([Large LP Master Problems](../user-guide/solver-guide.md#large-lp-master-problems)), and MGA and SPORES alternatives by the dual simplex (§ 15.6). With Gurobi and no LP method, all of them are solved by barrier, without crossover.

---


## 16. Per-Technology Investment Model


The master invests per **technology**, not per existing generator: candidate technologies and battery technologies are defined separately from the existing fleet, and each has its own investment variables per node that may build it (its sites, §3.1).

### 16.1 Technology Configuration


Technologies are defined per system, keyed by name. Per-node fields are lists with one value per node:

```yaml
technologies:
  solar_pv:
    name: Solar PV
    type: Renewable
    fuel: Solar
    invest_cost: [800000.0]       # $/MW per node
    invest_max_power: [500.0]     # MW per node (cumulative cap)
    Availability: solar_profile.csv
    eff_at_rated: [1.0]
    degradation_rate: [0.005]
    lifetime: 25
    fixed_cost: [18000.0]         # $/MW per year (fixed O&M)
    maintenance_cost: [2.0]       # $/MWh

battery_technologies:
  li_ion:
    name: Li-Ion Storage
    invest_cost_power: [150000.0]   # $/MW
    invest_cost_energy: [200000.0]  # $/MWh
    invest_max_power: [200.0]       # MW
    invest_max_capacity: [800.0]    # MWh
    min_duration_hours: 1.0
    max_duration_hours: 4.0
    efficiency_charge: [0.95]
    efficiency_discharge: [0.95]
    degradation_rate: [0.0]
    lifetime: 15
```

See the [Configuration Reference](../reference/config-reference.md) for all fields.

### 16.2 Cumulative Capacity


The capacity of technology \(k\) at its site of node \(n\) in year \(y\) is the sum of its surviving, degraded investments (CUM-1b), and each bus of the node holds its share of it (§3.1); battery technologies follow CUM-3. Investments retire when their age reaches the technology's `lifetime`.

### 16.3 Virtual Generators


Technology investments become **virtual generators** (and virtual batteries) for operational dispatch. After the master problem solves, the runner:

1. Computes cumulative investment per technology per year
2. Creates synthetic generator entries with `rated_power = cumulative_investment`
3. Passes these virtual generators to the operational dispatch adapter
4. Gives them the availability profile and cost parameters of the technology, including its `fuel_cost_curve` (per bus), so the dispatch prices built capacity with the same bidding curve the master planned with (see the note on cost curves above)

The cumulative capacity is the master's, each build already degraded by its age (CUM-1b, CUM-3), so the virtual units get no further degradation. A virtual battery's `fixed_cost` is scaled by its rated / degraded power, so its fixed O&M stays on the power built, as the master charges it (OBJ-3c).

---

## References

The capacity expansion formulation draws on the general framework for generation expansion planning reviewed by Koltsaklis and Dagoumas [**[24]**](../reference/bibliography.md#ref24). The importance of embedding operational flexibility constraints within planning models is analyzed by Palmintier and Webster [**[25]**](../reference/bibliography.md#ref25) and Poncelet et al. [**[26]**](../reference/bibliography.md#ref26). The interaction between unit commitment constraints and generation expansion is studied by Schwele et al. [**[35]**](../reference/bibliography.md#ref35), which motivates ESFEX's two-stage decomposition approach. The role of operational detail in planning models with high variable RE shares is reviewed by Helistö et al. [**[36]**](../reference/bibliography.md#ref36). Representative day selection and time series aggregation methods follow Kotzur et al. [**[22]**](../reference/bibliography.md#ref22) and Nahmmacher et al. [**[37]**](../reference/bibliography.md#ref37); for a broader review see Hoffmann et al. [**[23]**](../reference/bibliography.md#ref23). The MGA/SPORES methodology for near-optimal space exploration follows Lombardi et al. [**[7]**](../reference/bibliography.md#ref7) and DeCarolis [**[8]**](../reference/bibliography.md#ref8); see also Neumann and Brown [**[38]**](../reference/bibliography.md#ref38). The optimization is formulated via JuMP [**[20]**](../reference/bibliography.md#ref20) and solved with HiGHS [**[21]**](../reference/bibliography.md#ref21) by default.

See the [full bibliography](../reference/bibliography.md) for complete citation details.
