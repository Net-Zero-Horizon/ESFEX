# Operational Dispatch


The operational dispatch determines the hourly generation schedule that meets demand at minimum cost while respecting all physical and policy constraints. It is implemented in `power_system.jl` and solved for each temporal window within each planning year. The window size is controlled by `rolling_horizon_hours`.

Three operating modes are available:

- **Economic dispatch (ED):** Generator commitment is fixed to 1; the problem is a continuous LP.
- **Unit commitment (UC):** Generator on/off status is a binary decision variable (an integer number of units online for a plant of several units, see GEN-6), yielding a MIP with minimum up/down times and startup costs.
- **Development:** Identical to ED but includes investment decision variables for capacity expansion screening.

---


## 1. Sets and Indices

| Symbol | Description | Julia Range |
|--------|-------------|-------------|
| \(g \in \mathcal{G}\) | Generators | `1:n_gen` |
| \(b \in \mathcal{B}\) | Batteries (storage systems) | `1:n_bat` |
| \(n \in \mathcal{N}\) | Buses (electrical nodes) | `1:n_bus` |
| \(i \in \mathcal{I}\) | Geographic nodes (each groups one or more buses) | `1:n_node` |
| \(t \in \mathcal{T}\) | Time steps of `resolution_hours` each | `1:hours` |
| \(s \in \mathcal{S}\) | Demand sectors | `keys(sectoral_demand)` |
| \(\ell \in \mathcal{L}\) | Transmission lines (physical) | `1:n_line` |
| \(k \in \mathcal{K}\) | AC/DC converters | `1:n_acdc` |
| \(f \in \mathcal{F}\) | Frequency converters | `1:n_freq` |

The mapping from bus to geographic node is given by `bus_to_node[n]`, written as \(n_i\). Each bus carries a `demand_fraction` \(\alpha_n\) of its parent node's demand; a bus with `role: connection` carries no demand (\(\alpha_n = 0\) in every balance and bound below). The demand of a node with no bus that carries demand enters no balance and cannot be served or shed by the model: it is added to the results as load shedding at that node, at \(C^{\text{VOLL}}\) per MWh in the load-shedding cost and the objective (a constant).

Generators, batteries, load shedding and electrolyzer power are indexed by bus. Curtailment, CO2 emissions, reserves, sectoral load shedding, flexible demand, EV fleet and rooftop curtailment are indexed by node; where a node-level quantity enters a bus balance it is multiplied by \(\alpha_n\). Per-node configuration arrays (capacities, costs, `invest_max`) are mapped onto the buses before the model is built.

Generator and battery variables exist only for the (unit, bus) pairs with installed capacity; the model has no variables, and so no zero-capacity constraints, for the other pairs.

---


## 2. Decision Variables


### 2.1 Generator Variables

| Variable | Indices | Domain | Units | Description |
|----------|---------|--------|-------|-------------|
| \(p_{g,n,t}\) | \(g,n,t\) | \(\geq 0\) | MW | Generator output (`gen_output`) |
| \(u_{g,n,t}\) | \(g,n,t\) | \(\{0,1\}\) (UC), \(\{0,\dots,N_{g,n}\}\) (UC, \(N_{g,n} > 1\) units) or \(=1\) (ED) | -- | Generator status: units online (`gen_status`) |
| \(v_{g,n,t}\) | \(g,n,t\) | \([0,N_{g,n}]\) | -- | Units started (`gen_startup`); UC mode only |

### 2.2 Battery Variables

| Variable | Indices | Domain | Units | Description |
|----------|---------|--------|-------|-------------|
| \(p^{\text{ch}}_{b,n,t}\) | \(b,n,t\) | \(\geq 0\) | MW | Charge power (`bat_charge`) |
| \(p^{\text{dis}}_{b,n,t}\) | \(b,n,t\) | \(\geq 0\) | MW | Discharge power (`bat_discharge`) |
| \(E_{b,n,t}\) | \(b,n,t\) | \(\geq 0\) | MWh | State of charge (`bat_soc`); index 1 = initial |
| \(\text{spill}_{b,n,t}\) | \(b,n,t\) | \(\geq 0\) | MW | Battery spillage (`bat_spillage`); optional per battery |

### 2.3 Network Variables

| Variable | Indices | Domain | Units | Description |
|----------|---------|--------|-------|-------------|
| \(f_{\ell,t}\) | \(\ell,t\) | free | MW | Power flow per physical line (`power_flow_by_line`; the `power_flow` result sums the lines between each bus pair) |

### 2.4 Converter Variables

| Variable | Indices | Domain | Units | Description |
|----------|---------|--------|-------|-------------|
| \(p^{\text{rect}}_{k,t}\) | \(k,t\) | \(\geq 0\) | MW | AC-to-DC rectification power (`acdc_rectify`) |
| \(p^{\text{inv}}_{k,t}\) | \(k,t\) | \(\geq 0\) | MW | DC-to-AC inversion power (`acdc_invert`) |
| \(p^{A \to B}_{f,t}\) | \(f,t\) | \(\geq 0\) | MW | Frequency converter A-to-B flow (`freq_flow_a_to_b`) |
| \(p^{B \to A}_{f,t}\) | \(f,t\) | \(\geq 0\) | MW | Frequency converter B-to-A flow (`freq_flow_b_to_a`) |

### 2.5 Reserve and Reliability Variables

| Variable | Indices | Domain | Units | Description |
|----------|---------|--------|-------|-------------|
| \(r^{\text{sta}}_{n,t}\) | \(n,t\) | \(\geq 0\) | MW | Static reserve provision (`reserve_static`) |
| \(r^{\text{dyn}}_{n,t}\) | \(n,t\) | \(\geq 0\) | MW | Dynamic reserve provision (`reserve_dynamic`) |
| \(\lambda^{\text{sta}}_{n,t}\) | \(n,t\) | \(\geq 0\) | MW | Static reserve shortage (`reserve_static_loss`) |
| \(\lambda^{\text{dyn}}_{n,t}\) | \(n,t\) | \(\geq 0\) | MW | Dynamic reserve shortage (`reserve_dynamic_loss`) |
| \(\text{LS}_{n,t}\) | \(n,t\) | \(\geq 0\) | MW | Load shedding per bus (`load_shed`) |
| \(\text{CU}_{i,t}\) | \(i,t\) | \(\geq 0\) | MW | Renewable curtailment per node (`curtailment`) |
| \(\phi\) | -- | \(\geq 0\) | MWh | RE target shortfall of the window (`re_target_shortfall`): one variable, created only with an RE target (RE-1). The year's mid-term run has one per window (`re_target_shortfall_p{p}` from the second on) |
| \(s^{\text{cap}}\) | -- | \(\geq 0\) | MWh | Renewable energy of the committed steps above what they may use of the year's growth cap (`re_growth_cap_over_s{k}_t1`): one variable per system, created only with a growth cap (RE-2) |
| \(H_t\) | \(t\) | \(\geq 0\) | MW-s | Inertia shortfall (`loss_of_inertia`) |

### 2.6 Emissions Variables

| Variable | Indices | Domain | Units | Description |
|----------|---------|--------|-------|-------------|
| \(\text{CO2}_{i,t}\) | \(i,t\) | \(\geq 0\) | tCO2/h | CO2 emission rate at node and step (`co2_emissions`); × \(\Delta t\) for tonnes |
| \(\xi^{\text{CO2}}\) | scalar (one per system in a multi-system run) | \(\geq 0\) | tonnes | CO2 budget violation slack (`co2_budget_violation`) |

### 2.7 EV Fleet Variables

| Variable | Indices | Domain | Units | Description |
|----------|---------|--------|-------|-------------|
| \(p^{\text{ev,ch}}_{n,t}\) | \(n,t\) | \(\geq 0\) | MW | EV charging power (`ev_charging`) |
| \(p^{\text{v2g}}_{n,t}\) | \(n,t\) | \(\geq 0\) | MW | Vehicle-to-grid power (`ev_v2g`) |
| \(E^{\text{ev}}_{n,t}\) | \(n,t\) | \(\geq 0\) | MWh | EV fleet SOC (`ev_soc`); index 1 = initial |
| \(\ell^{\text{ev}}_{n,t}\) | \(n,t\) | \(\geq 0\) | MWh | Unserved driving energy (`ev_loss`) |

### 2.8 Sectoral Demand Variables

| Variable | Indices | Domain | Units | Description |
|----------|---------|--------|-------|-------------|
| \(\text{LOL}_{s,n,t}\) | \(s,n,t\) | \(\geq 0\) | MW | Per-sector load shedding (`loss_of_load_sectoral`) |
| \(\Delta_{s,n,t,t'}\) | \(s,n,t,t'\) | \(\geq 0\) | MW | Demand of flexible sector \(s\) shifted from step \(t\) to \(t'\) (`demand_shift`, `shift_{s}_{n}_{t}_{t'}`) |

### 2.9 Other Variables

| Variable | Indices | Domain | Units | Description |
|----------|---------|--------|-------|-------------|
| \(p^{\text{elz}}_{n,t}\) | \(n,t\) | \([0, \bar{P}^{\text{elz}}_n]\) | MW | Electrolyzer power consumption, summed over the system's electrolyzers (`electrolyzer_power[e,n,t]`); each one is at most the rated power; consecutive steps differ by at most `ramp_up` / `ramp_down` × rated power × \(\Delta t\) (no limit when the ramp is 0) |
| \(\text{RC}_{n,t}\) | \(n,t\) | \(\geq 0\) | MW | Rooftop solar curtailment (`rooftop_curtailment`) |

---


## 3. Objective Function


The total system cost over the window is minimized. Terms priced per MWh are written below as sums of MW over time steps; in the model they are multiplied by the time step \(\Delta t\) (`resolution_hours`). Annual terms (the fixed O&M of generators, batteries and electrolyzers) are multiplied by the window's share of the year, \(T \Delta t / 8760\) (`hours_per_year`), so the windows of a year add up to one annual charge. Start-ups are events inside the window and are charged in full:

\[
\min \; Z = \Delta t \left( Z^{\text{op}} + Z^{\text{bat}} + Z^{\text{pen}} + Z^{\text{sec}} + Z^{\text{CO2}} + Z^{\text{conv}} + Z^{\text{elz}} + Z^{\text{shift}} + Z^{\text{spill}} \right) + \frac{T \Delta t}{8760} \left( Z^{\text{fix}} + Z^{\text{bat,fix}} + Z^{\text{elz,fix}} \right) + Z^{\text{start}} \tag{OBJ}
\]

Implemented in `build_objective!()`. A few terms are added to the objective by the constraint builders that create their variables: the converter cost (OBJ-11, `charge_converter_costs!`), the year-end battery SOC shortfall (BAT-5), the N-1 shortfall (N1-1, N1-2), the line flow cost (OBJ-17) and the operating budget excess (COST-1).

### 3.1 Operational Costs

\[
Z^{\text{op}} = \sum_{g,n,t} \left( c^{\text{fuel}}_{g,n} + c^{\text{maint}}_{g,n} \right) p_{g,n,t} \tag{OBJ-1}
\]

where \(c^{\text{fuel}}_{g,n}\) and \(c^{\text{maint}}_{g,n}\) are the per-MWh fuel and maintenance (variable O&M) costs. The sums are restricted to buses where \(\bar{P}_{g,n} > 0\). A unit whose `fuel` is a key of the `fuels` block pays its `fuel_cost` grown to the window's year at that fuel's `price_growth_rate`: \(c^{\text{fuel}}_{g,n} = \texttt{fuel\_cost}_{g,n}\,(1 + g^{price}_f)^{y - y_0}\), with \(y_0\) the first planning year, as the master charges it. Offer curves (§3.1.1) are not grown.

#### 3.1a Generator Fixed O&M

\[
Z^{\text{fix}} = \sum_{g,n} c^{\text{fix}}_{g,n} \, \bar{P}^{\text{eff}}_{g,n} \tag{OBJ-1a}
\]

with \(c^{\text{fix}}_{g,n}\) the generator's `fixed_cost` ($ per MW per year), \(\bar{P}^{\text{eff}}_{g,n}\) its power in service (DEG-1: degraded, 0 past its `life_time`). It is charged whether or not the unit runs: an annual term, prorated to the window in (OBJ), and reported as `fixed_om_cost` with the batteries' (OBJ-3c). After a master run the dispatch receives the master's capacity (degraded, life-extended, built) as rated power, so the dispatch and the master charge the same MW. Earlier versions charged `fixed_cost` per MWh generated.

#### 3.1.1 Piecewise-Linear (PWL) Fuel Cost Decomposition

When a generator has a `fuel_cost_curve` configured (see [Configuration Reference](../reference/config-reference.md#costcurveconfig)), the flat fuel cost \(c^{\text{fuel}}_{g,n}\) is replaced by a piecewise-linear (PWL) cost formulation that decomposes the generator output into segments with increasing marginal costs.

**Segment variables.** The generator output is decomposed into \(K\) segments:

\[
p_{g,n,t} = \sum_{k=1}^{K} p^{(k)}_{g,n,t} \tag{PWL-1}
\]

Each segment is bounded by the segment's fraction of rated capacity:

\[
0 \leq p^{(k)}_{g,n,t} \leq f_k \cdot \bar{P}^{\text{eff}}_{g,n} \quad \forall k \in \{1, \ldots, K\} \tag{PWL-2}
\]

where \(f_k\) is the fraction of rated capacity assigned to segment \(k\) (with \(\sum_k f_k = 1\)) and \(\bar{P}^{\text{eff}}_{g,n}\) is the effective rated capacity at bus \(n\).

**Segment costs.** Each segment has a marginal cost \(c_k\) ($/MWh), and the total fuel cost for the generator replaces the flat-cost term in Eq. (OBJ-1):

\[
Z^{\text{op,pwl}}_{g,n} = \sum_{t} \sum_{k=1}^{K} c_k \cdot p^{(k)}_{g,n,t} \tag{PWL-3}
\]

**Convexity.** The marginal costs must be non-decreasing (\(c_1 \leq c_2 \leq \cdots \leq c_K\)). This ensures that the LP solver fills the cheaper segments first, which is necessary for the decomposition to correctly represent the cost curve without requiring explicit ordering constraints.

**Flat curve special case.** When `curve_type = "flat"`, \(K = 1\), \(f_1 = 1\) and \(c_1\) is `flat_price`, so the unit's output is priced at `flat_price` instead of its fuel cost (one segment variable per step). Without a `flat_price` (or with `flat_price` equal to the fuel cost), or with no curve configured, \(c_1 = c^{\text{fuel}}_{g,n}\) and the formulation reduces exactly to the original Eq. (OBJ-1) with no additional variables or constraints. The master problem follows the same rule for generators, batteries and candidate technologies.

**Stepwise curves.** Each block in the `blocks` list directly maps to a segment: \(f_k = \text{block}_k.\text{fraction}\), \(c_k = \text{block}_k.\text{price}\).

**Linear and exponential curves.** The continuous curve is approximated by `num_segments` equal-width segments. The marginal cost for each segment is evaluated at the segment midpoint.

!!! note "Battery discharge cost curves"
    The same PWL decomposition is available for battery discharge via `discharge_cost_curve`. In this case, the discharge power \(p^{\text{dis}}_{b,n,t}\) is decomposed into segments with non-decreasing marginal costs, and the total discharge cost replaces the flat maintenance cost in Eq. (OBJ-3):

    \[
    p^{\text{dis}}_{b,n,t} = \sum_{k=1}^{K} p^{\text{dis},(k)}_{b,n,t}, \quad Z^{\text{bat,pwl}}_{b,n} = \sum_{t} \sum_{k=1}^{K} c^{\text{dis}}_k \cdot p^{\text{dis},(k)}_{b,n,t}
    \]

    A flat curve (one segment) prices the whole discharge at its `flat_price`, as for generators; a flat curve at the battery's `throughput_degradation_cost` changes nothing and is skipped.

### 3.2 Startup Costs (UC mode only)

\[
Z^{\text{start}} = \sum_{g,n,t} \frac{c^{\text{su}}_{g,n}}{N_{g,n}} \, v_{g,n,t} \tag{OBJ-2}
\]

`start_up_cost` \(c^{\text{su}}_{g,n}\) is the cost of starting the whole plant at the node, so each of its \(N_{g,n}\) units (`num_units`, GEN-6) costs \(c^{\text{su}}_{g,n} / N_{g,n}\) per start; with one unit (the default) a start costs the full `start_up_cost`. Start-ups are charged in full, in the objective and in the `startup_cost` breakdown; they are not prorated like the annual one-off terms.

### 3.3 Battery Maintenance Cost

\[
Z^{\text{bat}} = \sum_{b,n,t} c^{\text{bat,maint}}_{b,n} \left( p^{\text{ch}}_{b,n,t} + p^{\text{dis}}_{b,n,t} \right) \tag{OBJ-3}
\]

### 3.3b Battery Throughput Degradation Cost

\[
Z^{\text{bat,thr}} = \sum_{b,n,t} c^{\text{thr}}_{b,n} \cdot p^{\text{dis}}_{b,n,t} \tag{OBJ-3b}
\]

Represents the wear cost of cycling energy through the battery, modelling the economic impact of throughput-related degradation on cell lifetime. The cost is applied to **discharge only** (each MWh discharged represents one full unit of cycled energy). Typical values range from 2 $/MWh (flow batteries) to 15 $/MWh (lead-acid), with Li-ion around 5 $/MWh.

- \(c^{\text{thr}}_{b,n}\) — throughput degradation cost ($/MWh discharged), from `bat.throughput_degradation_cost[n]`
- Defaults to 0 when not specified (backward-compatible)

### 3.3c Battery Fixed Cost

\[
Z^{\text{bat,fix}} = \sum_{b,n} c^{\text{fix}}_{b,n} \, P^{\text{dis}}_{b,n} \tag{OBJ-3c}
\]

with \(c^{\text{fix}}_{b,n}\) the battery's `fixed_cost` ($ per MW per year) and \(P^{\text{dis}}_{b,n}\) its rated `MaxDischargePower` (not degraded; none when BAT-1's degraded rating is 0, past its `life_time`). An annual term, prorated to the window in (OBJ); it is reported with the generators' fixed O&M (OBJ-1a, `fixed_om_cost`). The master problem charges it each year on the rated discharge power in service. A battery the master built arrives at its degraded power with no further degradation; its `fixed_cost` is scaled by rated / degraded power, so it too pays on its rated power.

### 3.4 Penalty Costs

\[
Z^{\text{pen}} = \underbrace{C^{\text{VOLL}} \sum_{i,t} m_{i,t} \Big(\sum_{n \in i} \text{LS}_{n,t} - \sum_{s} \text{LOL}_{s,i,t}\Big)}_{\text{load shedding not attributed to a sector}} + \underbrace{C^{\text{CU}} \sum_{i,t} \text{CU}_{i,t}}_{\text{curtailment}} + \underbrace{C^{\text{r,sta}} \sum_{i,t} \lambda^{\text{sta}}_{i,t}}_{\text{static reserve}} + \underbrace{C^{\text{r,dyn}} \sum_{i,t} \lambda^{\text{dyn}}_{i,t}}_{\text{dynamic reserve}} \tag{OBJ-4a}
\]

\[
+ \underbrace{C^{\text{ine}} \sum_t H_t}_{\text{inertia}} + \underbrace{C^{\text{ev}} \sum_{n,t} \ell^{\text{ev}}_{n,t}}_{\text{EV loss}} + \underbrace{C^{\text{FRE}} \, \phi}_{\text{RE target}} \tag{OBJ-4b}
\]

\[
+ \underbrace{C^{\text{CO2,bud}} \, \xi^{\text{CO2}}}_{\text{CO2 budget violation}} + \underbrace{C^{\text{RC}} \sum_{n,t} \text{RC}_{n,t}}_{\text{rooftop curtailment}} \tag{OBJ-4c}
\]

Without sectoral demand the \(\text{LOL}\) terms are absent, \(m_{i,t} = 1\) and all shed load costs \(C^{\text{VOLL}}\). With sectors, each sector's shed load is priced through \(Z^{\text{sec}}\) (OBJ-5), which carries VOLL times the sector's criticality; only the remainder that no sector accounts for (SEC-2) is priced here, so no shed MWh is counted twice. The remainder's multiplier is the demand-weighted mean of the node's sector criticalities in that step,

\[
m_{i,t} = \frac{\sum_s \kappa_s D^{\text{sec}}_{s,i,t}}{\sum_s D^{\text{sec}}_{s,i,t}},
\]

and 1 where no sector has demand at the node. Curtailment is priced at `penalties.curtailment_cost` (default 20 \$/MWh); there is no hard curtailment cap in the dispatch (the master problem's annual ratio cap is described in [Capacity Expansion](capacity-expansion.md#836-annual-curtailment-limit)).

### 3.5 Sectoral Load Shedding Penalties

\[
Z^{\text{sec}} = \sum_{s,n,t} C^{\text{VOLL}} \cdot \kappa_s \cdot \text{LOL}_{s,n,t} \tag{OBJ-5}
\]

where \(\kappa_s\) is the criticality weight for sector \(s\). Higher criticality sectors incur a higher penalty per unit of load shed, causing the optimizer to shed lower-criticality sectors first.

### 3.6 CO2 Emission Cost

\[
Z^{\text{CO2}} = C^{\text{CO2}} \sum_{g,n,t} \frac{e_{\text{fuel}(g)}}{\eta_{g,n}} \, p_{g,n,t} \tag{OBJ-6}
\]

where \(e_f\) is the emission factor of the fuel of generator \(g\) in tonnes CO2 per MWh of fuel (`fuels.<fuel>.emission_factor`), and \(\eta_{g,n}\) the unit's efficiency at rated power at node \(n\) (`eff_at_rated`), so \(e_f/\eta_{g,n}\) is t per MWh of electricity. A unit without an efficiency (\(\leq 0\)) uses \(e_f\) directly.

### 3.7 Flexible Demand

Flexible demand is shifted in time (SHIFT-1, OBJ-13), not curtailed: reducing a sector's demand is load shedding, priced by its criticality (OBJ-5). There is no flexible-curtailment benefit term.

### 3.8 V2G Compensation (reported, not in the objective)

\[
Z^{\text{V2G}} = \sum_{n,t} \pi_t \, p^{\text{v2g}}_{n,t} \tag{OBJ-8}
\]

The payment to EV owners for V2G energy, priced at the electricity price \(\pi_t\) (or at the constant `v2g_compensation` when no price is given). It is a transfer between agents, not a system cost: the value of V2G is already the generation it displaces in the power balance. It is therefore computed and reported in the cost breakdown (`v2g_compensation`) but not subtracted from the objective.

### 3.9 Battery Spillage Cost

\[
Z^{\text{spill}} = \sum_{b,n,t} \pi_t \cdot \text{spill}_{b,n,t} \tag{OBJ-9}
\]

Opportunity cost of energy discharged from batteries without grid injection, at the electricity price \(\pi_t\) (1 % of VOLL when no price vector is given).

### 3.10 Investment Costs

The dispatch has no investment costs: it builds nothing. In a `development` run each year's dispatch runs as `economic_dispatch` (or `unit_commitment` with `use_uc_in_dispatch`) on the capacity the master problem keeps and builds, which arrives as existing capacity. It still counts as a `development` run for `n1_security.apply_to_modes` and for the fuel model's end-of-window tank fill ([Primary Energy](primary-energy.md), PE-5).

### 3.11 Converter Costs

\[
Z^{\text{conv}} = \sum_{k,t} c^{\text{var}}_k \left( p^{\text{rect}}_{k,t} + p^{\text{inv}}_{k,t} \right) + \sum_{f,t} c^{\text{var}}_f \left( p^{A \to B}_{f,t} + p^{B \to A}_{f,t} \right) \tag{OBJ-11}
\]

Added by `charge_converter_costs!()` after `add_converter_constraints!()` has created the converter variables (`build_objective!()` runs before them), and reported as `converter_cost`.

### 3.12 Electrolyzer Costs

\[
Z^{\text{elz}} = \sum_{n,t} \left(c^{\text{elz,var}}_n + c^{\text{water}} h_n\right) p^{\text{elz}}_{n,t} \tag{OBJ-12}
\]

\[
Z^{\text{elz,fix}} = \sum_n \bar{P}^{\text{elz}}_n \, c^{\text{elz,fix}}_n \tag{OBJ-12b}
\]

with \(c^{\text{water}}\) the `water_cost` (\$/kg), \(h_n\) the kg of hydrogen per MWh drawn ([Electrolyzer](electrolyzer.md#5-objective-terms)) and \(c^{\text{elz,fix}}_n\) the `fixed_cost` (\$ per MW per year), an annual term prorated to the window in (OBJ). \(\bar{P}^{\text{elz}}_n\) includes the electrolyzer power the master built. Both are reported as `electrolyzer_cost`. Earlier versions charged `fixed_cost` per MW and per hour.

### 3.13 Demand Shifting Cost

\[
Z^{\text{shift}} = \sum_{s,n,t,t'} |t - t'| \, \Delta t \cdot \gamma^{\text{shift}} \cdot \Delta_{s,n,t,t'} \tag{OBJ-13}
\]

where \(\gamma^{\text{shift}}\) is the `demand_shift_cost_rate` (\$ per MWh and per hour moved) and \(|t - t'| \, \Delta t\) the shift distance in hours.

### 3.14 Reservoir Costs

Spilled reservoir water is charged at the electricity price \(\pi_t\) (1 % of VOLL when no price vector is given). See [Reservoir Hydropower](reservoir-hydro.md).

### 3.15 Line Flow Cost

Lines with a `cost_per_mw_km` (the inter-system links of a merged multi-system run) pay \(c^{\text{flow}}_l\) = `length_km × cost_per_mw_km` (\$/MWh, the `flow_cost` of `TransmissionLineData`) for the energy they carry in either direction, as the master does:

\[
Z^{\text{flow}} = \Delta t \sum_{l,t} c^{\text{flow}}_l \, a_{l,t}, \qquad a_{l,t} \geq f_{l,t}, \quad a_{l,t} \geq -f_{l,t} \tag{OBJ-17}
\]

(`line_flow_abs_l*_t*_pos/neg`, `add_line_flow_costs!`), reported as `line_flow_cost`. Lines without a cost get no variables. It needs the per-line DC flows, so it has no effect in ACOPF runs.

!!! note "Complete objective"
    The objective is (OBJ) above. \(Z^{\text{bat}}\) includes the throughput cost (OBJ-3b), \(Z^{\text{pen}}\) the EV, SOC, RE-target and rooftop penalties, and \(Z^{\text{spill}}\) both battery and reservoir spillage. The V2G compensation (OBJ-8) is reported but not part of the objective.

---


## 4. Constraint Families


### Generator Constraints

Implemented in `add_generator_constraints!()`.

#### GEN-1: Generator Capacity Limits

Every generator is limited by its capacity times its availability factor \(a_{g,n,t} \in [0,1]\):

\[
p_{g,n,t} \leq \bar{P}^{\text{eff}}_{g,n} \cdot a_{g,n,t} \quad \forall g, n, t \tag{GEN-1a}
\]

For renewables \(a\) is the capacity-factor profile; for other units it is 1 by default. A [scheduled interruption](../user-guide/scheduled-interruptions.md) multiplies \(a\) by the outage factor of its window (0 for a full outage), for any unit type, and the unit's `risk_coefficient` multiplies it in every hour ([RISK-18a](risk-resilience.md#61-hazard-aware-capacity-constraints)), as it does the unit's minimum output. \(\bar{P}^{\text{eff}}\) is the rated power in service (§5: degraded, 0 past the lifetime).

In unit commitment, every committed unit is also tied to its commitment status: every unit except a variable renewable and hydro. A **variable renewable** is a `Renewable` unit whose `fuel` is a resource without a fuel: sun (`Sun`, `Solar`, `PV`), wind (`Wind`), the ocean (`OTEC`, `Wave`, `Tidal`) or none (`None` or empty), or water (`Water`, `Hydro`) at a node where it has no reservoir (run of river); the fuel name is read without case, spaces, `_` or `-`. Its output only follows its availability (GEN-1a): it has no status or start-up variables, no minimum output and no minimum up/down times, holds no reserve (RES-3) and is not counted in the N-1 headroom, and it is what curtailment measures (CUR-1). Every other unit is dispatchable, a renewable one included: biomass, biogas, geothermal, waste and reservoir hydro hold reserve when `reservable`, and all of them but hydro are committed like thermal units. **Hydro is not committed** (fuel `Water`, `Hydro` or `Run-of-river`, with or without a reservoir): a hydro unit starts and stops in minutes and its water has no marginal cost, so it has no status or start-up variables, and its `min_power`, `start_up_cost` and minimum up/down times are not applied. It counts as a unit that is always online in the reserve (RES-3) and in the N-1 headroom, with all its available power. The flow a reservoir must release at least is `reservoir_min_release`, met by generating or spilling ([Reservoir hydro](reservoir-hydro.md)). This is how GenX (a minimum flow, no commitment) and PyPSA-Eur (commitment of thermal carriers only) treat it. As a committed unit its status was a tie without cost that the branch and bound could not close: a 48-hour dispatch with nine more such units took 590 s instead of 37 s, and 6 s without their minimum output. The renewable-energy share (RE-1) still counts every `Renewable` unit. Earlier versions exempted every `Renewable` unit without a reservoir: a biomass unit then had a free status (0 while it generated, no minimum output, no start-up paid), and a PV or wind unit had free, costless start-ups the solver left at arbitrary values.

\[
p_{g,n,t} \leq M_{g,n} \cdot u_{g,n,t}, \qquad M_{g,n} = \max\left(1.1 \cdot \max(\mathbf{D}),\; 10^4,\; 1.1 \, \bar{P}_{g,n}\right) \tag{GEN-1b}
\]

The big-M is per generator so that it never caps a large unit below its own capacity. In economic dispatch \(u = 1\) and GEN-1b is not added.

**Configuration parameters:**

- `generators[g].rated_power[n]` -- installed capacity (MW)
- `generators[g].availability[t,n]` -- time-varying availability profile

#### GEN-2: Minimum Generation (UC mode only)

\[
p_{g,n,t} \geq \underline{P}_{g,n} \cdot \bar{P}_{g,n} \cdot u_{g,n,t} \quad \forall g, n, t \tag{GEN-2}
\]

where \(\underline{P}_{g,n}\) is the minimum stable generation fraction (`min_power[n]`) and \(\bar{P}_{g,n}\) the degraded rated power, without investment. This ensures that when a generator is committed (\(u=1\)), it produces at least its minimum output.

#### GEN-3: Ramp Rate Constraints

\[
p_{g,n,t} - p_{g,n,t-1} \leq \bar{P}^{\text{eff}}_{g,n} \cdot \min\left(1, R^{\text{up}}_{g,n} \Delta t\right) \quad \forall g, n, t \geq 2 \tag{GEN-3a}
\]

\[
p_{g,n,t-1} - p_{g,n,t} \leq \bar{P}^{\text{eff}}_{g,n} \cdot \min\left(1, R^{\text{down}}_{g,n} \Delta t\right) + \bar{P}^{\text{eff}}_{g,n} \, [a_{g,n,t-1} - a_{g,n,t}]^+ \quad \forall g, n, t \geq 2 \tag{GEN-3b}
\]

where \(R^{\text{up}}_{g,n}\) and \(R^{\text{down}}_{g,n}\) are ramp rates in fractions of capacity per hour (`ramp_up[n]`, `ramp_down[n]`) and \(\Delta t\) is the time step (`resolution_hours`): with 6-hour steps a unit with `ramp_up: 0.1` may rise 60 % of its capacity from one step to the next. A rate of 0 means no ramp limit: the constraint is omitted (a literal zero would freeze the unit at its initial output). In rolling-horizon dispatch the same limits also apply between the last committed hour of one window and the first hour of the next.

Where \(R \Delta t \geq 1\) the ramp covers the whole rating in one step, and GEN-3 follows from GEN-1 and \(p \geq 0\): the dispatch has no ramp row for that unit and direction (with 2-hour steps, every unit that crosses its range in two hours or less). One row stays, the ramp down at a window's first step when the previous output is above the capacity (the capacity fell between two years). The master's days keep the row.

The last term of GEN-3b is the capacity that the unit loses with its availability \(a\) (\([x]^+ = \max(0, x)\)): a unit in outage stops at once, whatever its ramp rate. At a window's first step it is what the previous output exceeds the available capacity.

**With unit commitment** the ramp limits only the units that stay on. Let \(\rho^{x} = \min(1, R^{x}_{g,n} \Delta t)\), \(v\) the units started and \(w_{g,n,t} = v_{g,n,t} - u_{g,n,t} + u_{g,n,t-1}\) the units stopped, each of the \(N_{g,n}\) units (GEN-6; one by default) with the capacity \(c = \bar{P}^{\text{eff}}_{g,n} / N_{g,n}\). For a committed unit with \(\rho^{x} < 1\), GEN-3 is

\[
p_{g,n,t} - p_{g,n,t-1} \leq c \left[ \rho^{\text{up}} (u_{g,n,t} - v_{g,n,t}) + \max(\underline{P}_{g,n}, \rho^{\text{up}}) \, v_{g,n,t} - \underline{P}_{g,n} \, w_{g,n,t} \right] \tag{GEN-3c}
\]

\[
p_{g,n,t-1} - p_{g,n,t} \leq c \left[ \rho^{\text{down}} (u_{g,n,t} - v_{g,n,t}) + \max(\underline{P}_{g,n}, \rho^{\text{down}}) \, w_{g,n,t} - \underline{P}_{g,n} \, v_{g,n,t} \right] + \bar{P}^{\text{eff}}_{g,n} \, [a_{g,n,t-1} - a_{g,n,t}]^+ \tag{GEN-3d}
\]

A unit starts at up to its minimum stable output, or at what its ramp allows in the step when that is more, and stops from up to that level. This is the clustered form of GenX. With GEN-3a and GEN-3b a unit whose `min_power` is above its ramp in one step could never start, nor stop.

**Configuration parameters:**

- `generators[g].ramp_up[n]` -- ramp up limit as fraction of capacity per hour
- `generators[g].ramp_down[n]` -- ramp down limit as fraction of capacity per hour

#### GEN-4: Startup Detection (UC mode only)

\[
v_{g,n,t} \geq u_{g,n,t} - u_{g,n,t-1} \quad \forall g, n, t \tag{GEN-4}
\]

For \(t=1\), the previous status \(u_{g,n,0}\) is that of the previous window's last kept step (`generator_status_before`; off in the first window of a year). The startup variable \(v_{g,n,t}\) captures the transition from off to on.

#### GEN-5: Minimum Up/Down Time (UC mode only)

**Minimum up time:** once a generator starts, it must remain on for at least \(T^{\text{up}}_g\) hours:

\[
u_{g,n,t} \geq u_{g,n,\tau} - u_{g,n,\tau-1} \quad \forall g, n, t, \; \tau \in [\max(1, t - T^{\text{up}}_g + 1),\, t] \tag{GEN-5a}
\]

**Minimum down time:** once a generator shuts down, it must remain off for at least \(T^{\text{down}}_g\) hours:

\[
1 - u_{g,n,t} \geq u_{g,n,\tau-1} - u_{g,n,\tau} \quad \forall g, n, t, \; \tau \in [\max(1, t - T^{\text{down}}_g + 1),\, t] \tag{GEN-5b}
\]

**Configuration parameters:**

- `generators[g].min_up_time[n]` -- minimum on-time (hours)
- `generators[g].min_down_time[n]` -- minimum off-time (hours)

The windows above count time steps: \(T^{\text{up}}_g\) and \(T^{\text{down}}_g\) are the minimum times in hours divided by the time step (`resolution_hours`) and rounded up, so 8 h at 6-hour steps spans 2 steps.

**Across rolling windows.** A window is given the status of the unit in the steps before it (`generator_status_before`), as many as the longest minimum time, from as many windows as they span. A unit that started, or stopped, \(k\) steps before the end of the previous window's kept part, with \(k\) shorter than its minimum time, keeps its status for the steps that are left, as PyPSA's `up_time_before` and `down_time_before`:

\[
u_{g,n,t} \geq 1 \quad t \leq T^{\text{up}}_g - k, \qquad
u_{g,n,t} \leq 0 \quad t \leq T^{\text{down}}_g - k \tag{GEN-5s}
\]

A unit that a scheduled outage leaves without the power to run at its minimum output is off, and what was left of its minimum up time ends there. An `overlap_hours` as long as the longest `min_up` lets the window that starts a unit see all the time it has to stay on.

#### GEN-6: Plants of Several Units (clustered unit commitment)

A generator's capacity at a node is made of \(N_{g,n}\) identical units (`num_units[n]`, default 1). With \(N_{g,n} = 1\) the plant is one on/off unit and GEN-1b to GEN-5 above apply unchanged. With \(N_{g,n} > 1\), unit commitment decides how many units are online: \(u_{g,n,t} \in \{0, \dots, N_{g,n}\}\) is an integer, \(v_{g,n,t} \in [0, N_{g,n}]\) counts the units started, and every unit has the rating \(\bar{P}_{g,n} / N_{g,n}\), with \(\bar{P}_{g,n}\) the plant's degraded rated power as in GEN-2. GEN-1b, GEN-2 and GEN-5 are replaced by

\[
\underline{P}_{g,n} \, \frac{\bar{P}_{g,n}}{N_{g,n}} \, u_{g,n,t} \;\leq\; p_{g,n,t} \;\leq\; \frac{\bar{P}_{g,n}}{N_{g,n}} \, u_{g,n,t} \tag{GEN-6a}
\]

\[
u_{g,n,t} \leq \left\lceil N_{g,n} \, a_{g,n,t} \right\rceil \tag{GEN-6b}
\]

\[
U_{g,n,t} + \sum_{\tau = \max(1,\, t - T^{\text{up}}_g + 1)}^{t} v_{g,n,\tau} \;\leq\; u_{g,n,t} \tag{GEN-6c}
\]

\[
D_{g,n,t} + \sum_{\tau = \max(1,\, t - T^{\text{down}}_g + 1)}^{t} \left( v_{g,n,\tau} - u_{g,n,\tau} + u_{g,n,\tau-1} \right) \;\leq\; N_{g,n} - u_{g,n,t} \tag{GEN-6d}
\]

while GEN-1a (\(p \leq \bar{P}^{\text{eff}} a\)), GEN-3 (its form with commitment) and GEN-4 hold as written.

- **GEN-6a**: each online unit runs between its minimum stable output (`min_power` is a fraction of one unit's rating) and its rating. A plant can follow a load below its whole-plant minimum by running fewer units.
- **GEN-6b**: the availability \(a_{g,n,t}\) (profile × scheduled-outage factor × `risk_coefficient`) is read as the share of the plant's units available. With GEN-1a it caps the output at \(\bar{P}^{\text{eff}} a\), and GEN-6b keeps the committed units to those that are available, rounded up: at 30 % availability a 2-unit plant can commit one unit (\(\lceil 0.6 \rceil\)), and a 4-unit plant two units (\(\lceil 1.2 \rceil\)) that share 1.2 units' worth of power. A derated plant whose availability is below `min_power` can still run units, while a single-unit plant with \(a < \underline{P}\) cannot be committed (GEN-1a and GEN-2 exclude each other). The constraint is added only for steps with \(\lceil N a \rceil < N\); \(10^{-6}\) is subtracted before rounding up, so 0.30000001 × 10 counts as 3 units.
- **GEN-6c** (minimum up time, added when \(T^{\text{up}}_g \geq 2\) steps): the units started in the last \(T^{\text{up}}_g\) steps are still online.
- **GEN-6d** (minimum down time, added when \(T^{\text{down}}_g \geq 2\) steps): \(v_{g,n,\tau} - (u_{g,n,\tau} - u_{g,n,\tau-1})\) is the number of units shut down in step \(\tau\); those shut down in the last \(T^{\text{down}}_g\) steps cannot be online again.
- \(v\) has only a lower bound (GEN-4): a larger value costs more and only tightens GEN-6c and GEN-6d, so at the optimum it equals the units started and GEN-6d counts the units shut down. Units are identical, so which unit stops is not modelled: the plant may stop a unit that has met its minimum up time while a younger one keeps running.
- \(U_{g,n,t}\) and \(D_{g,n,t}\) are the units the previous windows started, or stopped, less than \(T^{\text{up}}_g\) (\(T^{\text{down}}_g\)) steps before \(t\) (GEN-5s), \(U_{g,n,t}\) up to the units an outage leaves able to run.
- \(u_{g,n,0}\), the units online at the end of the previous window (the last step of `generator_status_before`), is capped at \(N_{g,n}\).

The start-up cost of a unit is \(c^{\text{su}}_{g,n} / N_{g,n}\) (OBJ-2). Ramp limits (GEN-3) apply to the plant's total output, counting the units that stay on, start and stop. Spinning reserve (RES-3) and the N-1 headroom count the capacity of the units online, \(\min(\bar{P}_{g,n} u_{g,n,t} / N_{g,n},\; \bar{P}_{g,n} a_{g,n,t})\), and the dynamic reserve (RES-2a) \(\alpha^{\text{dyn}} \bar{P}_{g,n} u_{g,n,t} / N_{g,n}\). Economic dispatch and the master problem (LP) do not use \(N_{g,n}\): the master's linear start-ups (with `use_uc_in_dispatch`) already price a MW started at \(c^{\text{su}}_{g,n} / \bar{P}_{g,n}\), which is \(c^{\text{su}}_{g,n} / N_{g,n}\) per unit.

**Units of master-built and life-extended capacity.** Capacity the master builds from a candidate technology reaches the dispatch as a generator of \(\lceil P / \text{unit\_size} \rceil\) units at each bus it is placed on (\(P\) the MW at that bus, `unit_size` of the technology; one unit when `unit_size` is 0, the default). An existing plant keeps its `num_units` while the master keeps at least its degraded rating \(\bar{P}_{g,n}\); when it keeps less (a partial life extension), it keeps \(\lceil N_{g,n} \, P / \bar{P}_{g,n} \rceil\) units (at least 1), whole units of the original size with the last one possibly smaller.

**Results.** `gen_status` holds the units online and `gen_startup` the units started (0/1 for single-unit plants); at node level they are summed over the node's buses. Each dataset records the generator's units per node in the attribute `num_units` ([HDF5 output schema](../reference/hdf5-output-schema.md)).

**Configuration parameters:**

- `generators[g].num_units[n]` -- identical units at node \(n\) (integer ≥ 1, default 1)
- `technologies[k].unit_size[n]` -- size of one unit built at node \(n\) (MW, default 0 = one unit)

---


### Battery Constraints

Implemented in `add_battery_constraints!()`.

#### BAT-1: Charge/Discharge Power Limits

\[
p^{\text{ch}}_{b,n,t} \leq \bar{P}^{\text{ch}}_{b,n} \, o_{b,t} \quad \forall b, n, t \tag{BAT-1a}
\]

\[
p^{\text{dis}}_{b,n,t} \leq \bar{P}^{\text{dis}}_{b,n} \, o_{b,t} \quad \forall b, n, t \tag{BAT-1b}
\]

where \(\bar{P}^{\text{ch}}_{b,n}\) and \(\bar{P}^{\text{dis}}_{b,n}\) are the maximum charge and discharge power ratings in service (degraded, 0 past the lifetime, DEG-2) and \(o_{b,t} \in [0,1]\) is the scheduled-interruption factor (1 outside outage windows) times the battery's availability profile `Availability` (1 without one) and its `risk_coefficient` (default 1).

A battery with energy capacity but neither charge nor discharge power at a node cannot move energy: its capacity counts as 0 there, so it stores nothing and none of the SOC conditions below apply to it.

#### BAT-2: SOC Dynamics

\[
E_{b,n,t+1} = E_{b,n,t} \cdot (1 - \rho_b) + \left( \eta^{\text{ch}}_b \, p^{\text{ch}}_{b,n,t} - \frac{p^{\text{dis}}_{b,n,t}}{\eta^{\text{dis}}_b} - \text{spill}_{b,n,t} \right) \Delta t \quad \forall b, n, t \tag{BAT-2}
\]

where:

- \(\rho_b\) is the self-discharge rate per time step (`self_discharge[n]`)
- \(\Delta t\) is the time step (`resolution_hours`): power in MW becomes energy in MWh
- \(\eta^{\text{ch}}_b\) is the charging efficiency (`charge_efficiency[n]`)
- \(\eta^{\text{dis}}_b\) is the discharging efficiency (`discharge_efficiency[n]`)
- \(\text{spill}_{b,n,t}\) is an optional spillage term for batteries that allow energy release without grid injection

#### BAT-3: Initial SOC

\[
E_{b,n,1} = E^{0}_{b,n} \quad \forall b, n \tag{BAT-3}
\]

where \(E^{0}_{b,n} = \min(\max(\text{soc\_initial}_{b,n}, \underline{E}_b), \overline{E}_b) \times \bar{E}^{\text{eff}}_{b,n}\) is the initial energy stored, given as a fraction of capacity and kept within `soc_min` and `soc_max`. In rolling-horizon dispatch every window after the first starts instead from the energy (MWh) the previous window left, clamped to \([\underline{E}_b \bar{E}^{\text{eff}}_{b,n}, \overline{E}_b \bar{E}^{\text{eff}}_{b,n}]\) (§10.2).

#### BAT-4: SOC Bounds

\[
E_{b,n,t+1} \geq F_{b,n,t+1} \quad \forall b, n, t \tag{BAT-4a}
\]

\[
E_{b,n,t+1} \leq \overline{E}_b \cdot \bar{E}^{\text{eff}}_{b,n} \quad \forall b, n, t \tag{BAT-4b}
\]

where \(\underline{E}_b\) and \(\overline{E}_b\) are the minimum and maximum SOC fractions (`soc_min[n]`, `soc_max[n]`), and \(\bar{E}^{\text{eff}}_{b,n}\) is the effective capacity (including investment). The floor is \(F_{b,n,t} = \underline{E}_b \bar{E}^{\text{eff}}_{b,n}\) as long as the battery can charge at least its self-discharge. In steps where it cannot (an outage, zero availability), self-discharge takes it below that floor, and the floor is what charging at full power can hold:

\[
F_{b,n,1} = \underline{E}_b \bar{E}^{\text{eff}}_{b,n}, \qquad
F_{b,n,t+1} = \min\left( \underline{E}_b \bar{E}^{\text{eff}}_{b,n},\; (1 - \rho_b) F_{b,n,t} + \eta^{\text{ch}}_b \bar{P}^{\text{ch}}_{b,n} o_{b,t} \Delta t \right)
\]

The upper limit is firm, as in the master problem, PyPSA (`max_hours`) and GenX. It can always be met: the energy a window starts with is at most \(\overline{E}_b \bar{E}^{\text{eff}}_{b,n}\) (BAT-3), no row forces a battery to charge, and without charging the SOC only falls. Earlier versions let the SOC exceed it through a slack priced at `penalties.soc_violation` (10⁶ \$/MWh); the slack was never used, and it kept presolve from turning the row into a bound on the SOC variable, which made the mid-term reservoir schedule (HYD-7) over twice as slow on a system with many batteries.

**Configuration parameters:**

- `batteries[b].soc_min[n]` -- minimum SOC as fraction of capacity
- `batteries[b].soc_max[n]` -- maximum SOC as fraction of capacity (never below `soc_min`)

#### BAT-5: End-of-Year SOC Floor

Inside a year the rolling windows chain the SOC (each window starts from the SOC where the previous one's kept part ended), so intermediate windows have no end-of-window condition. Only the last window of each year (or the single window when `use_rolling_horizon: false`) gets a soft floor at the SOC the battery had at the start of the year, \(E^{\text{year}}_{b,n}\):

\[
E_{b,n,T+1} + s^{\text{end}}_{b,n} \geq E^{\text{year}}_{b,n} \cdot (1 - \epsilon), \qquad s^{\text{end}}_{b,n} \geq 0 \quad \forall b, n \tag{BAT-5}
\]

where \(\epsilon\) is the `soc_end_tolerance`. The shortfall \(s^{\text{end}}\) costs \(0.1 \cdot C^{\text{LOL}} / \Delta t\) per MWh in the objective: well above any generation cost, so the battery is refilled from generation, but below the cost of load shedding, so load is never shed to refill it, and a last window too short to refill stays feasible. It is reported in the cost breakdown's `soc_violation_cost` (earlier versions left it out of every component, so the breakdown's total exceeded the sum of its parts).

!!! note "Why the year-end floor matters"
    Each year restarts from the configured `soc_initial`. Without the floor the last window would empty the batteries and the year would get that stored energy for free. The master problem creates no stored energy either: each of its days ends at the level it starts with ([Capacity Expansion](capacity-expansion.md), BAT-M).

#### BAT-6: Charge and Discharge Share the Converter

\[
\frac{p^{\text{ch}}_{b,n,t}}{\bar{P}^{\text{ch}}_{b,n}} + \frac{p^{\text{dis}}_{b,n,t}}{\bar{P}^{\text{dis}}_{b,n}} \leq o_{b,t} \quad \forall b, n, t \tag{BAT-6}
\]

for a battery with both charge and discharge power. Charge and discharge pass through the same converter, so the share of its power spent charging is not available for discharging (`add_shared_power_limit!`). This is the tightest linear form of "charge or discharge" (the convex hull of the two modes) and the limit GenX applies to storage with symmetric charge and discharge. It holds at any step length: a battery that charges for part of the step and discharges for the rest meets it, and so does a group of units of which some charge while others discharge.

Both flows in the same step remain possible within the limit, and the dispatch uses them where the nodal price is negative, that is, where a surplus is curtailed at a cost (`curtailment_cost`): the round-trip losses then dispose of energy for less than curtailing it does. A battery whose cost per MWh lost, \(\left(c^{\text{m}} + \eta^{\text{ch}}\eta^{\text{dis}}(c^{\text{m}} + c^{\text{deg}})\right) / \left(1 - \eta^{\text{ch}}\eta^{\text{dis}}\right)\) with \(c^{\text{m}}\) its `maintenance_cost` and \(c^{\text{deg}}\) its `throughput_degradation_cost`, is above the curtailment cost never does. Forbidding it outright takes a binary variable per battery, bus and step, which ESFEX does not add: the dispatch would no longer be a linear program and would lose its nodal prices.

Earlier versions had a charge status \(\delta \in [0,1]\) with \(p^{\text{ch}} \leq M\delta\), \(p^{\text{dis}} \leq M(1-\delta)\) and \(M = 2\max(\bar{P}^{\text{ch}}, \bar{P}^{\text{dis}})\). At \(\delta = 0.5\) both rows are looser than BAT-1, so they restricted nothing and a battery ran both flows at full power in a step with a negative price.

#### BAT-7: Minimum Cycling Requirement

\[
\sum_t p^{\text{ch}}_{b,n,t} \geq \frac{\gamma^{\text{cycle}} \cdot \bar{E}_{b,n} \cdot T_{\text{days}}}{T^{\text{cycle}}_{\text{period}}} \quad \forall b, n \tag{BAT-7}
\]

where \(\gamma^{\text{cycle}}\) is the `min_cycling_ratio` and \(T^{\text{cycle}}_{\text{period}}\) is `min_cycling_period_days`. Ensures batteries are actively utilized.

The requirement never makes a window infeasible. It is capped at what the battery can charge in the window, \(\sum_t \bar{P}^{\text{ch}}_{b,n} o_{b,t}\) (no requirement for a battery out of service the whole window), and a shortfall the battery cannot avoid (ramp limits, …) enters the left-hand side as a slack \(s^{\text{cyc}}_{b,n} \geq 0\) priced at \(0.1 \cdot C^{\text{LOL}}\) per MWh (\(0.1 \cdot C^{\text{LOL}} \Delta t\) per MW of charge per step): far above the cost of charging, so the battery cycles whenever it can, but below load shedding.

#### BAT-8: Spillage Power Limit

\[
\text{spill}_{b,n,t} \leq \bar{P}^{\text{dis}}_{b,n} \quad \forall b, n, t \tag{BAT-8}
\]

Only applies to batteries with `spillage = true`.

#### BAT-9: Ramp Limits

\[
-R^{\text{down}}_{b,n} \Delta t \, \bar{P}^{x}_{b,n} \leq p^{x}_{b,n,t} - p^{x}_{b,n,t-1} \leq R^{\text{up}}_{b,n} \Delta t \, \bar{P}^{x}_{b,n} \quad \forall b, n, t, \; x \in \{\text{ch}, \text{dis}\} \tag{BAT-9}
\]

Charge and discharge each rise by at most `ramp_up` and fall by at most `ramp_down` (fraction of their rated power per hour) per step. A ramp of 0, or \(R \Delta t \geq 1\), sets no limit. The power that a battery loses with its availability (a scheduled interruption, or a technology's profile) is not limited by `ramp_down`, as in GEN-3b. At \(t = 1\) the previous rolling window's last committed step is \(p^{x}_{b,n,0}\) (`battery_charge_prev`, `battery_discharge_prev`); the first window and a new year start free. The master problem applies the same limits within each representative day.

---


### Reserve Constraints

Implemented in `add_reserve_constraints!()`.

Reserve is headroom: capacity kept free, which does not enter the power balance. A battery holds it only with stored energy behind it (RES-0b). Each node has its own requirement, but the requirement is met **per system**: the requirements of all the nodes of a system \(S\) are held in the free capacity of every reservable generator (\(\mathcal{G}^{\text{res}}\), `reservable: true` and not a variable renewable, see GEN-1b: biomass and reservoir hydro hold reserve, PV and wind do not) and reservable battery (\(\mathcal{B}^{\text{res}}\), `reservable: true`) of that system, wherever it is. A node with demand and no unit of its own is covered by the headroom of the rest of its system. In a merged multi-system run each original system keeps its own requirement and only its own units' headroom counts (development-zone nodes belong to the system of the bus they connect to); a single-system run is one system. The headroom at node \(n\) is

\[
H_{n,t} = \sum_{g \in \mathcal{G}^{\text{res}}} \left( \bar{P}_{g,n} \cdot a_{g,n,t} \cdot u_{g,n,t} - p_{g,n,t} \right) + \sum_{b \in \mathcal{B}^{\text{res}}} \left( \rho_{b,n,t} + \kappa_{b,n,t} \right)
\]

where \(u_{g,n,t}\) is the commitment status in unit commitment (an offline unit holds no spinning reserve) and 1 otherwise. For a plant of \(N_{g,n} > 1\) units the term \(\bar{P}_{g,n} a_{g,n,t} u_{g,n,t}\) is replaced by the capacity of the units online, \(\min(\bar{P}_{g,n} u_{g,n,t} / N_{g,n},\; \bar{P}_{g,n} a_{g,n,t})\) (GEN-6), through a variable bounded by both. A battery can cut its charge by \(\kappa_{b,n,t}\) and can raise its discharge by \(\rho_{b,n,t}\), within its power and within the energy it stores (`battery_upward_reserve!`):

\[
\kappa_{b,n,t} \leq p^{\text{ch}}_{b,n,t}, \qquad
\rho_{b,n,t} + p^{\text{dis}}_{b,n,t} \leq \bar{P}^{\text{dis}}_{b,n} \, o_{b,t} \tag{RES-0a}
\]

\[
\rho_{b,n,t} \, \frac{\tau_n}{\eta^{\text{dis}}_{b,n}} + \kappa_{b,n,t} \left( \eta^{\text{ch}}_{b,n} \min(\tau_n, \Delta t) + \frac{\max(\tau_n - \Delta t, 0)}{\eta^{\text{dis}}_{b,n}} \right) \leq E_{b,n,t+1} - F_{b,n,t+1} \tag{RES-0b}
\]

with \(\bar{P}^{\text{dis}}_{b,n} \, o_{b,t}\) its discharge limit (degraded rating × outage factor × availability, \(o_{b,t}\) as in BAT-1), \(E_{b,n,t+1}\) the state of charge the step's schedule ends at, \(F\) the lowest level allowed (BAT-4a) and \(\tau_n\) the hours the reserve must be sustained, the node's `reserve_duration` (1 hour when the configuration gives none). RES-0b is the energy the reserve takes from that level when it is called for \(\tau_n\) hours: the discharge added, the charge that no longer arrives during the step and, for the hours past the step, where no charge is known to be cut, the discharge that replaces it. With \(\tau_n \leq \Delta t\), a battery that only charges holds the whole charge it can cut whatever it stores (the energy of that charge is in \(E_{b,n,t+1}\)); one that discharges holds what its level after the step's discharge sustains; and charging and discharging in the same step adds no reserve. With `reserve_duration: 0` at the node there is neither variable: the battery holds \(\bar{P}^{\text{dis}}_{b,n} \, o_{b,t} - p^{\text{dis}}_{b,n,t} + p^{\text{ch}}_{b,n,t}\), its free power whatever it stores. \(\rho\) and \(\kappa\) (`bat_reserve[b,n,t]`, `bat_reserve_cut[b,n,t]`; rows `bat_reserve_power_*`, `bat_reserve_cut_*`, `bat_reserve_energy_*`) exist only for the batteries and steps a reserve rule reads: RES-3 here and the generation N-1 (N1-1), which read the same variables. In the master problem the battery's rating and energy are those in service that year (0 once retired, unless its life is extended).

#### Stored energy behind the reserve, on demand

RES-0a and RES-0b take two variables and three rows per battery, bus and step, and hold the reserve back in few steps. An economic dispatch window is built without them: in RES-3 and N1-1 a battery counts its free power, \(\bar{P}^{\text{dis}}_{b,n} \, o_{b,t} - p^{\text{dis}}_{b,n,t} + p^{\text{ch}}_{b,n,t}\). After each solve `optimize_on_demand!()` computes the most reserve every battery can hold in the solution within RES-0a and RES-0b, and finds the RES-3 and N1-1 rows that need more than that (by more than \(10^{-4}\) MW plus \(10^{-6}\) of what they count). For each of them the model gets RES-0a and RES-0b for the row's batteries and the row once more, named with `_stored` at its end, with \(\rho + \kappa\) in the place of the free power, and it is solved again, until no row is short. The first row stays: the model only gains rows and variables without a cost, so the solver's dual simplex goes on from its last basis.

The result is the optimum of the model with every row: where they are left out, the batteries can hold the reserve the solution counts on, and a model without them is a relaxation.

- A window solved more than once says so in the log, at debug level.
- The dual of a row written twice is the sum of both (`n1_gen_reserve_duals` adds them).
- Unit commitment, the AC formulations and the master problem write every row with the model. In unit commitment and in the master a second solve takes longer than the rows it leaves out save.
- A model file holds every row: `PowerSystemAdapter.write_lp()` writes the ones left out into the model before it writes the file.

Implemented in `battery_reserve.jl`.

#### RES-1: Static Reserve Requirement

\[
r^{\text{sta}}_{n,t} + \lambda^{\text{sta}}_{n,t} \geq R^{\text{sta}}_{n,t}, \qquad r^{\text{sta}}_{n,t} = \sigma^{\text{sta}}_{S,t} \, R^{\text{sta}}_{n,t}, \quad 0 \leq \sigma^{\text{sta}}_{S,t} \leq 1 \quad \forall S, n \in S, t \tag{RES-1}
\]

\(R^{\text{sta}}_{n,t}\) is either specified per node (`reserve_static_requirement[n]`) or defaults to `reserve_static_default_ratio` \(\times\) node demand. With the system's `operating_reserve: false` no node requires static or dynamic reserve, and the model has no reserve row. \(\sigma^{\text{sta}}_{S,t}\) is the share of the system's requirement that is held: every node of the system holds the same share, so a system shortfall is reported at each node in proportion to its requirement. The shortage slack \(\lambda^{\text{sta}}_{n,t}\) is penalized in the objective. RES-1 and its variables exist only where \(R^{\text{sta}}_{n,t} > 0\): a node without a requirement of its own and without demand in a step (or with a zero default ratio) has \(r^{\text{sta}} = \lambda^{\text{sta}} = 0\) there, and a system in which no node requires static reserve has no share \(\sigma^{\text{sta}}_{S,t}\).

#### RES-2: Dynamic Reserve

\[
\sum_{n \in S} r^{\text{dyn}}_{n,t} \leq \sum_{n \in S} \Big( \sum_{g \in \mathcal{G}^{\text{res}}} \alpha^{\text{dyn}} \cdot \bar{P}_{g,n} \cdot u_{g,n,t} + \sum_{b \in \mathcal{B}^{\text{res}}} \alpha^{\text{dyn}} \cdot \bar{P}^{\text{dis}}_{b,n} \, o_{b,t} \Big) \quad \forall S, t \tag{RES-2a}
\]

\[
r^{\text{dyn}}_{n,t} + \lambda^{\text{dyn}}_{n,t} \geq R^{\text{dyn}}_n, \qquad r^{\text{dyn}}_{n,t} = \sigma^{\text{dyn}}_{S,t} \, R^{\text{dyn}}_n, \quad 0 \leq \sigma^{\text{dyn}}_{S,t} \leq 1 \quad \forall S, n \in S, t \tag{RES-2b}
\]

where \(\alpha^{\text{dyn}}\) is the `dynamic_reserve_contribution` factor (fraction of rated power that can respond fast enough); for a plant of \(N_{g,n} > 1\) units \(\bar{P}_{g,n} u_{g,n,t}\) is read as \(\bar{P}_{g,n} u_{g,n,t} / N_{g,n}\), the rating of the units online (GEN-6). RES-2a and the share of RES-2b are added only for systems with a node with a dynamic requirement \(R^{\text{dyn}}_n > 0\) (`reserve_dynamic_requirement`); elsewhere \(r^{\text{dyn}} = 0\).

#### RES-3: Shared Headroom

\[
\sum_{n \in S} \left( r^{\text{sta}}_{n,t} + r^{\text{dyn}}_{n,t} \right) \leq \sum_{n \in S} H_{n,t} \quad \forall S, t \tag{RES-3}
\]

A MW of free capacity counts once: static and dynamic reserve are held in the same headroom. RES-3 is added for the systems and steps that require a reserve: with none to hold, it would only repeat that each unit stays within its capacity. When it is short, the shortfall is penalized through \(\lambda\); the model may also commit more units (unit commitment) or lower output and import, if that is cheaper than the penalty. Transmission limits are not checked for reserve: a MW of headroom counts for any node of its system.

---


### Power Balance Constraints


#### PB-1: Single-Bus Power Balance

Implemented in `add_demand_constraints!()`. For single-bus systems:

\[
\sum_g p_{g,n,t} + \sum_b p^{\text{dis}}_{b,n,t} + \alpha_n p^{\text{v2g}}_{n_i,t} + \text{LS}_{n,t} + \alpha_n P^{\text{roof}}_{n_i,t} \tag{PB-1}
\]

\[
= D_{n,t} + \alpha_n S_{n_i,t} + p^{\text{elz}}_{n,t} + \sum_b p^{\text{ch}}_{b,n,t} + \sum_g p^{\text{pump}}_{g,n,t} + \alpha_n p^{\text{ev,ch}}_{n_i,t} + \alpha_n \text{RC}_{n_i,t}
\]

where \(D_{n,t} = D^{\text{node}}_{t,n_i} \cdot \alpha_n\) is the bus demand derived from the parent node's demand scaled by the bus demand fraction, \(P^{\text{roof}}\) is behind-the-meter rooftop solar generation and \(p^{\text{pump}}\) is reservoir pumping. Reserves are not in the balance: they are free capacity (RES-1 to RES-3), not energy. \(S_{i,t} = \sum_{s} \left( \sum_{t'} \Delta_{s,i,t',t} - \sum_{t'} \Delta_{s,i,t,t'} \right)\) is the net demand shifted into step \(t\) at node \(i\) (SHIFT-1); it is spread over the node's buses like the demand.

!!! note "Curtailment is not in the power balance"
    Curtailment (\(\text{CU}_{i,t}\)) does not appear in the power balance equation. It represents energy that was never dispatched (the difference between available and used renewable generation), not energy that enters and then leaves the system.

**Load-shedding bound.** Load shedding sits on the supply side of the balance, so it is bounded by the demand at its own bus:

\[
\text{LS}_{n,t} \leq \max(D_{n,t},\, 0) \quad \forall n, t \tag{PB-1b}
\]

Connection buses have \(D_{n,t} = 0\) and so cannot shed. Without this bound the solver could "shed" more than a bus consumes and export the surplus, using load shedding as virtual generation. The same bound is applied in all three network formulations (`max_load_shed_b*` single-bus, `max_load_shed_dc_b*` DC-OPF, `max_load_shed_acopf_b*` AC-OPF).

#### DC-1: Multi-Bus Power Balance (KCL)

Implemented in `add_dc_constraints!()` in `transmission_dc.jl`. For multi-bus networks the same terms as PB-1 are balanced against the flows on the lines incident to the bus:

\[
\underbrace{\sum_g p_{g,n,t} + \sum_b p^{\text{dis}}_{b,n,t} + \alpha_n p^{\text{v2g}}_{n_i,t} + \text{LS}_{n,t} + \alpha_n P^{\text{roof}}_{n_i,t} + P^{\text{conv}}_{n,t}}_{\text{supply}} \tag{DC-1}
\]

\[
- \underbrace{\left( D_{n,t} + \alpha_n S_{n_i,t} + p^{\text{elz}}_{n,t} + \sum_b p^{\text{ch}}_{b,n,t} + \sum_g p^{\text{pump}}_{g,n,t} + \alpha_n p^{\text{ev,ch}}_{n_i,t} + \alpha_n \text{RC}_{n_i,t} \right)}_{\text{demand}} = \sum_{\ell} \left( K_{n,\ell} \, f_{\ell,t} + \tfrac{1}{2} |K_{n,\ell}| \, P^{\text{loss}}_{\ell,t} \right)
\]

where \(K_{n,\ell}\) is the bus-line incidence matrix element (\(+1\) if line \(\ell\) leaves bus \(n\), \(-1\) if it enters), \(P^{\text{conv}}_{n,t}\) aggregates AC/DC and frequency converter injections at the bus, and \(P^{\text{loss}}_{\ell,t}\) is the loss of line \(\ell\) by the model that `loss_model` sets (quadratic by default, zero with `none`): each end supplies half of it. See [Transmission Losses](dc-power-flow.md#transmission-losses).

The constraint reference is stored for dual price extraction.

#### DC-2: Kirchhoff's Voltage Law

\[
\sum_{\ell \in c} \sigma_{c,\ell}\, \frac{K\, x_\ell}{S_{\text{base}}}\, f_{\ell,t} = 0 \quad \forall c \in \mathcal{C}_t,\; t \tag{DC-2}
\]

where \(\mathcal{C}_t\) is a cycle basis of the lines in service at step \(t\), \(\sigma_{c,\ell} = \pm 1\) the direction in which cycle \(c\) runs line \(\ell\), \(x_\ell\) the line reactance in p.u. (values \(\leq 0\) are replaced by 0.01), \(S_{\text{base}}\) the system base power and \(K = 10^5\) (`kvl_*`). Parallel lines are cycles of two lines. A line whose scheduled-outage factor is 0 at a step is in no cycle at that step. A line with less than 0.1 MW capacity that cannot be expanded by investment has its flow fixed to 0 (`flow_zero_*`) and is in no cycle. See [DC Power Flow](dc-power-flow.md).

#### DC-3: Voltage Angles

\[
\theta_{j(\ell),t} = \theta_{i(\ell),t} - \frac{x_\ell}{S_{\text{base}}}\, f_{\ell,t}, \qquad \theta_{\text{slack},t} = 0 \quad \forall t \tag{DC-3}
\]

The model has no voltage-angle variables: the `voltage_angle` result is computed from the flows of the solved model, along the lines in service. Each island of the network has its own reference bus. The DC formulation has no angle-difference limit (`max_angle_diff_deg` applies to AC-OPF only).

#### DC-5: Line Capacity Limits

Implemented in `add_line_capacity_constraints!()`:

\[
-\bar{F}_\ell \, o_{\ell,t} \leq f_{\ell,t} \leq \bar{F}_\ell \, o_{\ell,t} \quad \forall \ell, t \tag{DC-5}
\]

where \(\bar{F}_\ell\) is the thermal capacity (in a `development` run, including what the master built in earlier years) and \(o_{\ell,t}\) is the scheduled-interruption factor of the line or transformer.

#### DC-6: Converter Capacity Limits

Implemented in `add_converter_constraints!()`:

\[
p^{\text{rect}}_{k,t} + p^{\text{inv}}_{k,t} \leq \bar{S}_k \, o_{k,t} \quad \forall k, t \tag{DC-6a}
\]

\[
p^{A \to B}_{f,t} + p^{B \to A}_{f,t} \leq \bar{S}_f \, o_{f,t} \quad \forall f, t \tag{DC-6b}
\]

where \(\bar{S}\) is the rated apparent power (MVA) of the converter and \(o\) its scheduled-interruption factor.

---


### Curtailment Constraints

Implemented in `add_curtailment_constraints!()`.

#### CUR-1: Curtailment Definition

\[
\text{CU}_{i,t} = \sum_{n \in i} \sum_{g \in \mathcal{G}^{\text{RE}}_{\text{var}}} \left( \bar{P}^{\text{eff}}_{g,n} \, a_{g,n,t} - p_{g,n,t} \right) \quad \forall i, t \tag{CUR-1}
\]

Curtailment is defined per node as the difference between available and dispatched variable renewable generation over the node's buses. \(\mathcal{G}^{\text{RE}}_{\text{var}}\) are the variable renewables (GEN-1b): a dispatchable unit (reservoir hydro, biomass, geothermal) that runs below its availability is not spilling anything and is not counted.

#### CUR-2: Curtailment Upper Bound

\[
\text{CU}_{i,t} \leq \sum_{n \in i} \sum_{g \in \mathcal{G}^{\text{RE}}_{\text{var}}} \bar{P}^{\text{eff}}_{g,n} \, a_{g,n,t} \quad \forall i, t \tag{CUR-2}
\]

Curtailment cannot exceed available renewable generation. In the dispatch, curtailment is priced at `curtailment_cost` (OBJ-4a) and not capped; the `max_curtailment_ratio` cap applies only in the master problem, over each year (see [Capacity Expansion](capacity-expansion.md#836-annual-curtailment-limit)).

---


### Renewable Penetration Constraint

Implemented in `add_renewable_constraint!()`.

#### RE-1: System-Wide Renewable Penetration Target

\[
\Delta t \sum_{g \in \mathcal{G}^{\text{RE}}, n, t} p_{g,n,t} + \phi \geq \tau^{\text{RE}} \cdot \Delta t \sum_{g \in \mathcal{G}, n, t} p_{g,n,t} \tag{RE-1}
\]

where:

- \(\Delta t\) is the temporal resolution (hours)
- \(\tau^{\text{RE}}\) is `re_penetration_target`; the constraint is added only when it is positive. `target_re_penetration` is a planning target: in a `development` run the dispatch of each year gets the master's RE target of that year, if it has one (capped at what the installed capacity can deliver), while `economic_dispatch` and `unit_commitment` runs (no master) apply no RE-penetration constraint. The achieved RE penetration is reported in every mode.
- In a multi-system run there is one RE-1 constraint per system \(s\), as in the master: the sums run over the generators at that system's nodes (a development-zone node counts with the system of the bus it connects to), with that system's value on its own RE path \(\tau^{\text{RE}}_s\), capped at what its own renewables can deliver for its own demand, and its own slack \(\phi_s\). A system's target is therefore met with its own generation, not with a neighbour's. The right side adds to the system's total generation its net imports, the flows of the branches that join it to the other systems, each taken in the middle of its branch (`system_net_imports`): with its own generation alone, importing relaxed the target, whatever the import was made from.
- the right side is \(\tau^{\text{RE}}\) times the window's total generation, every generator (\(\mathcal{G}\)) and the units the master built included: the RE share is renewable over total generation, as everywhere in ESFEX ([Master Problem § RE Penetration Trajectory](../user-guide/master-problem.md#re-penetration-trajectory)), so a 100 % target means no fossil generation (in a system linked to others, none beyond what it exports). Earlier versions measured it against the window's demand.

Battery discharge counts neither as renewable nor as generation: a battery may have been charged from fossil generation. The slack \(\phi\), the renewable energy the window is short of its target (MWh), costs \(C^{\text{FRE}}\) per MWh, so the target never makes the problem infeasible. It is one variable for the one constraint, as the master's annual shortfall (RE-2) and the CO2 budget's violation: of a rolling window, the committed steps carry their share of the window, `keep / hours` of its cost. It is energy of the window, not power of a step: its cost is not multiplied by \(\Delta t\).

In the year's mid-term run, whose model is the whole year, RE-1 is one row over the steps of each rolling window, look-ahead included, each with its own shortfall (`re_penetration_target_p{p}`, `re_target_shortfall_p{p}` from the second window on): the rows the windows will hold, so that the reservoir levels and the energy of the growth cap (RE-2) the windows take from that run are those of a year operated under them.

!!! note "RE penetration is measured against generation, not demand"
    The target \(\tau^{\text{RE}}\) is the share of the generation that must be renewable. The reported `re_penetration` of a window is the same ratio, and a year's is energy-weighted: the renewable generation of its windows (committed steps) over their total generation, not the mean of the windows' shares.

#### RE-2: Growth Cap of the Renewable Share

Implemented in `add_window_re_cap!()` (the runner adds it to each window once the objective is complete). Only in a `development` run, in the dispatch of the years its master plans, and only for a system whose `max_annual_increment` is below 1.

\[
\Delta t \sum_{g \in \mathcal{G}^{\text{RE}},\, n \in \mathcal{N}_s,\, t \leq K} p_{g,n,t} - s^{\text{cap}}_s \leq E^{\text{cap}}_{s,w} \tag{RE-2}
\]

over the window's committed steps \(t \leq K\), for the renewable generators at the nodes of system \(s\) (the systems of RE-1; battery discharge is not renewable generation). The master holds each system's renewable generation of a year within the share of demand of the year before plus `max_annual_increment` ([RE-3b](capacity-expansion.md)). The dispatch of year \(y\) holds the same cap, measured from its own year before:

\[
E^{\text{cap}}_{s,y} = \left( \rho^{\text{disp}}_{s,y-1} + \Delta\rho^{max}_s \right) D_{s,y}
\]

with \(D_{s,y}\) the system's demand of the year (MWh, the demand data, as in the master) and \(\rho^{\text{disp}}_{s,y-1}\) the renewable generation over demand that the dispatch of year \(y-1\) reached. Before the first year it is the initial share, from which the master measures its own first cap; for a year whose previous one is not dispatched in the run, the share the plan has for that year. So a year in which the dispatch uses less renewable energy than the plan lowers the next year's cap, and one in which it would use more than its cap is held at it.

The year's energy is a stock the windows draw from, as the water of a reservoir. Before the windows of a year the year is solved once as a linear program on steps of `temporal.mid_term_resolution_hours` (the mid-term schedule of [§10.3](#103-window-boundary-handling) and [HYD-7](reservoir-hydro.md#hyd-7-mid-term-schedule-rolling-horizon)), with the cap as one row of the year's energy \(E^{\text{cap}}_{s,y}\). That run gives the renewable energy \(R_{s,t}\) the year uses at each step \(t\) of the dispatch (that of each of its own steps, spread evenly over the steps of the dispatch it covers). The committed steps of window \(w\), the last of them step \(k_w\) of the year, may use what is left of the year's energy less what the schedule uses after them:

\[
E^{\text{cap}}_{s,w} = \max\!\left(0,\; E^{\text{cap}}_{s,y} - \sum_{w' < w} \left( E_{s,w'} - s^{\text{cap}}_{s,w'} \right) - \sum_{t > k_w} R_{s,t} \right)
\]

with \(E_{s,w'}\) the renewable energy the committed steps of an earlier window used. The committed steps therefore end with at least the energy the schedule keeps for the rest of the year, as a reservoir ends a window at or above its scheduled level (HYD-7). A window that uses less than the schedule leaves the rest to the next ones, and what the schedule does not use of the year's energy is there for any window. So in a year whose renewables cannot reach the cap the row limits no window whose committed steps end with a step of the schedule (windows of whole days on the default daily step): the schedule uses in each of its steps no more than the renewable energy \(A_{s,t}\) available in it, so with \(\sum_t A_{s,t} \leq E^{\text{cap}}_{s,y}\), \(E^{\text{cap}}_{s,w}\) is at least the energy available in the committed steps of \(w\). A window that ends inside a step of the schedule gets that step's energy in proportion to the time, whatever the hours it is available in: keep `temporal.mid_term_resolution_hours` no longer than the steps a window commits. Where the cap binds, the schedule decides in which steps the year's renewable energy goes, with the storage, the reservoirs and the year's demand and availability in it: a reservoir's water waits for the days it saves the most fuel.

Shared among the windows by an estimate of what each can use (per step, the lower of the available renewable power and the demand), the year's energy left the storage out: a sunny window, which stores for the night, was held under what it could use while the dull ones kept energy they had no use for, and the year ended under a cap it could not reach. In a two-year run of a 136-bus case (2 h steps, windows of 48 h with 24 h of look-ahead) whose second year has renewables for 14.72 % of its demand under a cap of 14.75 %, that split curtailed 4,525 MWh of them over 90 days; from the schedule, none is curtailed.

All the window's steps, the look-ahead after step \(K\) included, hold a second row (`re_growth_cap_ahead_s{k}`), up to the window's last step \(e_w\) of the year:

\[
\Delta t \sum_{g \in \mathcal{G}^{\text{RE}},\, n \in \mathcal{N}_s,\, t} p_{g,n,t} - s^{\text{cap}}_s - s^{\text{cap}+}_s \leq \max\!\left(0,\; E^{\text{cap}}_{s,y} - \sum_{w' < w} \left( E_{s,w'} - s^{\text{cap}}_{s,w'} \right) - \sum_{t > e_w} R_{s,t} \right)
\]

The look-ahead may use what the schedule has for its own steps and what the committed steps leave of theirs, so the window does not count on renewable energy the next ones will not have. Its slack \(s^{\text{cap}+}\) (`re_growth_cap_over_s{k}_t{K+1}`) is no cost of the committed steps, and what the committed steps are over, \(s^{\text{cap}}\), is not counted again in it. A window without look-ahead has no such row.

The mid-term run has the RE target rows (RE-1) the windows will have, one over the steps of each window, so its schedule leaves no window less renewable energy than the window's own target asks. The schedule is as fine as its steps: on daily means it places the year's energy among the days, not among the hours of a day, which the windows do within what the two rows allow. Where the cap binds and renewable energy is worth the same in several steps, the schedule's choice among them is not unique. If the mid-term run does not solve, the runner warns and the windows take the year's energy in their order, with nothing kept for the later ones.

The renewable energy the rows keep out is curtailed and pays `curtailment_cost` as any curtailment. The slack \(s^{\text{cap}}\) is for renewable output that cannot be curtailed (a reservoir's minimum release, say): it costs the higher of \(C^{\text{VOLL}}\) and \(C^{\text{FRE}}\) per MWh, as the master's (`window_re_cap_penalty`), its cost is the `re_growth_cap_cost` of the cost breakdown, and the runner warns for a year that has any. Energy above what a window may use is already priced, so it is not taken off the year's energy again.

The year's RE target (RE-1) is never above the cap's share: a target the cap keeps out of reach would only be paid as a shortfall. The results file has, per year and system, the share the cap allowed, the share of the year before and the share the dispatch reached (`re_growth_cap`, `re_growth_cap_anchor`, `re_demand_share`).

---


### CO2 Emission Constraints

Implemented in `add_co2_emissions_definition!()` and `add_co2_constraint!()`.

#### CO2-1: Emissions Definition

\[
\text{CO2}_{i,t} = \sum_{n \in i} \sum_g \frac{e_{\text{fuel}(g)}}{\eta_{g,n}} \cdot p_{g,n,t} \quad \forall i, t \tag{CO2-1}
\]

with \(e_f\) (t per MWh of fuel, from `fuel_co2`) and \(\eta_{g,n}\) as in OBJ-6.

#### CO2-2: CO2 Budget Constraint

\[
\Delta t \sum_{g,n,t} \frac{e_{\text{fuel}(g)}}{\eta_{g,n}} \cdot p_{g,n,t} \leq \frac{T \cdot \Delta t}{H_{\text{year}}} \cdot B^{\text{CO2}} + \xi^{\text{CO2}} \tag{CO2-2}
\]

In a multi-system run there is one CO2-2 constraint per system \(s\): the sum runs over the generators at that system's nodes, with that system's budget \(B^{\text{CO2}}_s\), slack \(\xi^{\text{CO2}}_s\) and penalty \(C^{\text{CO2,bud}}_s\) (its own `co2_budget` and `penalties.co2_budget_violation`); a development-zone node counts in the system of the bus the zone connects to; a system with the budget disabled has no constraint. A single system has one constraint over all nodes.

The annual CO2 budget \(B^{\text{CO2}}\) (`co2_budget`, tonnes/year) is scaled by the window fraction \(T \cdot \Delta t / H_{\text{year}}\), where \(H_{\text{year}}\) is the number of hours in the year (`hours_per_year`, always 8760, leap years included). The left-hand side is the window's emissions in tonnes (output × \(\Delta t\) × emission factor). The violation slack \(\xi^{\text{CO2}}\) is penalized by `co2_budget_violation_penalty` per tonne, once: in OBJ-4c its coefficient is \(C^{\text{CO2,bud}} / \Delta t\), so that the \(\Delta t\) of OBJ cancels.

---


### Inertia Constraint

Implemented in `add_inertia_constraints!()`.

#### INE-1: System Inertia Requirement

\[
\sum_{g,n} p_{g,n,t} \cdot h_{g,n} + \sum_{b,n} \left(p^{\text{ch}}_{b,n,t} + p^{\text{dis}}_{b,n,t}\right) \cdot h^{\text{bat}}_{b,n} + H_t \geq H^{\min}_t \quad \forall t \tag{INE-1}
\]

where:

- \(h_{g,n}\) is the inertia constant of generator \(g\) at bus \(n\) (`inertia[n]`)
- \(h^{\text{bat}}_{b,n}\) is the synthetic inertia constant of battery \(b\) (`inertia[n]`)
- \(H^{\min}_t\) is the minimum inertia requirement in MW·s (the system key `INERTIA_LIMIT_THRESHOLD`, default 0.1, or an hourly profile). It is an absolute value, not a fraction of demand or capacity (the Studio's Min. System Inertia field); the default 0.1 MW·s is effectively no requirement. The constraint is skipped in hours where it is \(\leq 0\)
- \(H_t\) is the inertia shortfall slack, penalized by `loss_of_inertia_penalty`

Inertia is contributed by synchronous generators proportionally to their output and by storage systems proportionally to their power throughput.

---


### EV Fleet Constraints

Implemented in `add_ev_constraints!()`.

#### EV-1: SOC Dynamics

\[
E^{\text{ev}}_{n,t+1} = E^{\text{ev}}_{n,t} + \eta^{\text{ev,ch}} \cdot p^{\text{ev,ch}}_{n,t} - \frac{p^{\text{v2g}}_{n,t}}{\eta^{\text{ev,dis}}} - \left(D^{\text{ev}}_{n,t} - \ell^{\text{ev}}_{n,t}\right) \quad \forall n, t \tag{EV-1}
\]

where \(D^{\text{ev}}_{n,t}\) is the driving energy drawn from the fleet battery (MWh). Driving consumes the stored energy, so over the window the grid must supply it (divided by \(\eta^{\text{ev,ch}}\)) and V2G can only return energy that is not used for driving. Charging can shift in time within the power and SOC limits.

#### EV-2: Unserved Driving Energy

\[
0 \leq \ell^{\text{ev}}_{n,t} \leq D^{\text{ev}}_{n,t} \quad \forall n, t \tag{EV-2}
\]

The slack \(\ell^{\text{ev}}_{n,t}\) is driving energy the fleet cannot supply, penalized in the objective at `penalties.ev_loss` (default: `loss_of_load`).

#### EV-3: Charging Power Limit

\[
p^{\text{ev,ch}}_{n,t} \leq \max\left( \frac{\bar{P}^{\text{ev,ch}}_{\text{kW}} \cdot N^{\text{ev}}_n}{1000},\; 2 \cdot D^{\text{ev}}_{n,t} \right) \quad \forall n, t \tag{EV-3}
\]

The maximum charging power is the aggregate fleet charging capacity (kW to MW conversion), with a floor of twice the driving consumption for feasibility.

#### EV-4: V2G Discharge Limit

\[
p^{\text{v2g}}_{n,t} \leq \frac{\bar{P}^{\text{ev,dis}}_{\text{kW}} \cdot N^{\text{ev}}_n}{1000} \cdot \alpha^{\text{ev}}_{n,t} \quad \forall n, t \tag{EV-4}
\]

where \(\alpha^{\text{ev}}_{n,t}\) is the EV availability profile (fraction of fleet connected to grid).

#### EV-5: SOC Bounds

\[
\underline{E}^{\text{ev}} \cdot \bar{E}^{\text{ev}}_n \leq E^{\text{ev}}_{n,t+1} \leq \overline{E}^{\text{ev}} \cdot \bar{E}^{\text{ev}}_n \quad \forall n, t \tag{EV-5}
\]

where \(\bar{E}^{\text{ev}}_n = E^{\text{ev}}_{\text{kWh}} \cdot N^{\text{ev}}_n / 1000\) is the total fleet battery capacity in MWh.

#### EV-6: Charging and V2G Share the Chargers

\[
\frac{p^{\text{ev,ch}}_{n,t}}{P^{\text{max,ch}}_{n,t}} + \frac{p^{\text{v2g}}_{n,t}}{P^{\text{max,v2g}}_{n,t}} \leq 1 \quad \forall n, t \tag{EV-6}
\]

with \(P^{\text{max,ch}}\) and \(P^{\text{max,v2g}}\) the limits of EV-3 and EV-4, where the fleet has V2G power at the step. A vehicle that charges does not discharge: the same rule as BAT-6, for the fleet as a group of vehicles. Earlier versions had a relaxed status variable that restricted nothing.

#### EV-7: Initial and Window-End SOC

\[
E^{\text{ev}}_{n,1} = E^{\text{ev},0}_n, \qquad E^{\text{ev}}_{n,T+1} = E^{\text{ev}}_{n,1} \quad \forall n \tag{EV-7}
\]

The fleet starts each window at its initial SOC (`initial_soc`, or `target_soc` × fleet capacity) and must return to it at the end of the window (`ev_soc_cyclic_n*`). Nodes without vehicles have all EV variables fixed to 0. See [EV Model](ev-model.md) for how the fleet parameters and profiles are built.

---


### Sectoral Demand Constraints

Implemented in `add_sectoral_demand_constraints!()`.

#### SEC-1: Per-Sector Cap

\[
\text{LOL}_{s,i,t} \leq D^{\text{sec}}_{s,i,t} \quad \forall s, i, t \tag{SEC-1}
\]

A sector cannot shed more than its own demand \(D^{\text{sec}}_{s,i,t}\) at the node (`sectoral_demand`, `sectoral_lol_cap_*`).

#### SEC-2: LOL Decomposition

\[
0 \;\leq\; \sum_{n \in i} \text{LS}_{n,t} - \sum_{s \in \mathcal{S}} \text{LOL}_{s,i,t} \;\leq\; \max\Big(0,\; D^{\text{node}}_{t,i} - \sum_{s} D^{\text{sec}}_{s,i,t}\Big) \quad \forall i, t \tag{SEC-2}
\]

The load shed on a node's buses is split into per-sector contributions plus an unclassified remainder (`sectoral_lol_sum_*`, `sectoral_lol_residual_*`). The remainder is bounded by the node demand that no sector accounts for: it is 0 when the sector shares cover the whole demand, and it keeps the split feasible at a node whose sectoral data is missing (for example after the Grid Builder split a node's demand across new buses). The remainder is priced at \(C^{\text{VOLL}} m_{i,t}\), the demand-weighted mean of the node's sector criticalities (OBJ-4a).

!!! note "Criticality ordering"
    Higher-criticality sectors receive a higher load shedding penalty in the objective (\(C^{\text{VOLL}} \cdot \kappa_s\)). With the per-sector cap SEC-1, the optimizer sheds the cheapest sector up to its demand before touching a dearer one. No explicit ordering constraint is needed.

---


### Demand Shifting Constraints

Implemented within `add_sectoral_demand_constraints!()`.

#### SHIFT-1: Shift-Out Capacity

\[
\sum_{t'} \Delta_{s,i,t,t'} \leq \phi_s \cdot D^{s}_{i,t} \quad \forall s, i, t \tag{SHIFT-1}
\]

Sectors with `is_flexible: true`, `flexibility_ratio` \(\phi_s > 0\) and `delay_tolerance` \(\tau_s > 0\) hours can move demand from step \(t\) to any step \(t'\) of the same window at most \(\tau_s\) hours earlier or later (\(|t - t'| \le \lfloor \tau_s / \Delta t \rfloor\)), at the same node. What leaves a step is at most \(\phi_s\) of the sector's demand there (`demand_shift_out_cap_*`). The net shifted demand \(S_{i,t}\) enters the power balance (PB-1, DC-1), so the energy is moved, not removed, and each MWh moved costs OBJ-13.

In a rolling window a shift does not cross the end of the committed hours (the window length minus `overlap_hours`): demand moved into the overlap would be dropped when the next window starts from the original profile. Shifts do not cross window boundaries either.

---


### N-1 Security Constraints

Implemented in `add_n1_security_constraints!()` (preventive) or, with `scopf_enabled`, in `add_scopf_constraints!()`. Both require `n1_security.enabled`.

#### N1-1: Generation N-1 (preventive)

\[
H^{\text{N1}}_t + s^{\text{N1,g}}_t \geq p_{g^*,n^*,t} \quad \forall t \tag{N1-1}
\]

where \((g^*, n^*)\) is the unit with the largest rated power in the system and \(H^{\text{N1}}_t\) is the headroom of everything else that could replace it: the same headroom as in RES-3 (reservable units other than variable renewables, counted only when online in unit commitment, plus the headroom of reservable batteries, within their stored energy as in RES-0b), summed over the system and excluding \((g^*, n^*)\). If the largest unit trips, the rest must be able to pick up its output (`n1_gen_reserve_system_t*`); the shortfall \(s^{\text{N1,g}}_t\) (`n1_gen_reserve_system_shortfall_t*`) keeps the problem feasible. Like the reserves, N1-1 holds **per system**: in a merged multi-system run each original system has its own largest unit, covered only by its own units' and batteries' headroom (`n1_gen_reserve_system_s{k}_t*`, shortfall `n1_gen_reserve_system_s{k}_shortfall_t*`, for system \(k\)); earlier versions had one requirement, the largest unit of all systems, covered by the headroom of every system.

#### N1-2: Transmission N-1 (preventive)

\[
-\bar{F}_{\ell} \cdot \omega - s^{\text{N1,l}}_{\ell,t} \leq f_{\ell,t} \leq \bar{F}_{\ell} \cdot \omega + s^{\text{N1,l}}_{\ell,t} \quad \forall \ell: \bar{F}_{\ell} > 0, \; t \tag{N1-2}
\]

where \(\omega\) is the `transmission_reserve_factor`. Every transmission line with positive capacity is critical, each line (all its circuits together) on its own flow (`n1_trans_reserve_l*`, over-flow slack `n1_trans_over_l*`).

Both slacks are priced at `loss_of_reserve_static` per MW and time step (reported as `n1_security_shortfall_cost`), so an insecure fleet or network shows up as a cost instead of an infeasible model.

With `generation_reserve_type: percentage` the right-hand side of N1-1 is `generation_reserve_percentage` × the system's total demand of step \(t\) instead of the largest unit's output, and no unit is excluded from \(H^{\text{N1}}_t\) (same constraint and shortfall names).

`critical_line_threshold`, `contingency_depth`, `redistribution_mode`, `pi_screening_threshold`, `transformer_contingencies` and `battery_contingencies` configure the post-hoc contingency analysis of the Studio's single-line diagram, not the optimisation.

#### SCOPF variant

With `scopf_enabled`, post-contingency limits replace N1-2. For every pair of branches \(l \neq k\), lines and transformers, with non-negligible LODF, the post-contingency flow stays within the branch's whole capacity (no reserve factor; × its scheduled outage factor):

\[
-\bar{F}_l - o_{l,t} \leq f_{l,t} + \text{LODF}_{l,k} \, f_{k,t} \leq \bar{F}_l + o_{l,t} \quad \forall l, k, t \tag{N1-3}
\]

(`scopf_line*_outage*_t*_pos/neg`), where \(o_{l,t}\) is branch \(l\)'s worst post-contingency overload (`scopf_over_l*_t*`). Generation N-1 is either N1-1 (`scopf_n1_gen_reserve_t*`) or, with `corrective_enabled`, a re-dispatch form: every unit other than \((g^*, n^*)\) and the variable renewables, reservable or not, contributes its headroom \(h_{g,n,t}\) up to what it can ramp in one step, plus the headroom of every battery, reservable or not (`n1_corrective_gen_t*`):

\[
\sum_{(g,n) \neq (g^*,n^*)} r_{g,n,t} + \sum_{b,n} \left( \bar{P}^{\text{dis}}_{b,n} \, o_{b,t} - p^{\text{dis}}_{b,n,t} + p^{\text{ch}}_{b,n,t} \right) + s^{\text{N1,g}}_t \geq p_{g^*,n^*,t}, \quad r_{g,n,t} \leq \min\left(h_{g,n,t}, \bar{P}_{g,n} R^{\text{up}}_{g,n} \Delta t\right) \tag{N1-4}
\]

All SCOPF slacks are priced like the preventive ones. The N1-3 rows are not in the model when it is built: the solve adds the ones its solution passes and solves again until none is passed, which gives the optimum with all of them (see [Limits on demand](dc-power-flow.md#limits-on-demand)).

**Configuration parameters** (section `n1_security:`):

- `enabled` -- master switch for N-1 constraints (default false)
- `generation_enabled`, `transmission_enabled` -- enable each part
- `transmission_reserve_factor` -- fraction \(\omega\) of line capacity usable under N-1 (default 0.70)
- `scopf_enabled`, `corrective_enabled` -- SCOPF variant and corrective generation N-1
- `compute_security_cost` -- re-solve each window without N-1 and report the objective difference as `n1_security_cost` (see [Cost of N-1 security](dc-power-flow.md#cost-of-n-1-security))

---


### Annual Operating Budget

Implemented in `add_operating_budget!()` (the runner adds it to each window once the objective is complete, primary energy included, and to the year's mid-term run). The year's budget \(B^{op}\) is `max_annual_operating_cost` (\$/yr) where the system sets it. Otherwise, in a `development` run whose annual budget covers the operation too (`budget_scope: total`), it is what the capital the plan pays that year leaves of `max_annual_investment`:

\[
B^{op}_y = \max\!\left(0,\; B - I_y\right)
\]

with \(I_y\) the investment of the year's budget row in the master ([BUD-1](capacity-expansion.md#72-budget-constraint-bud): the builds of the year and, with a `lead_time`, the parts of later builds paid in it; in a myopic run, what each year's master pays in it). The year the master budgeted is so the year the dispatch operates: the master counts the operation of its representative days against the budget, the dispatch that of the whole year. Without either there is no budget row; a budget of the investment alone (`budget_scope: investment`) plays no part in the dispatch.

The year's budget is a stock the windows draw from, shared among them by the year's mid-term run (below). In the first year of that 136-bus run (a budget of 3,220.5 M\$, 1,422.7 M\$ of it invested, 100 \$ per \$ above it) the dispatch without the budget spent 18.9 M\$ more than the 1,797.8 M\$ left and left 6.12 TWh unserved. With it the year spends the 1,797.8 M\$ and leaves 6.19 TWh unserved, as its mid-term run, the year as one program on daily steps, does (the master's representative days: 6.43 TWh). Shared among the windows by their demand, the same budget left 50.9 M\$ unspent at the end of the year and 6.47 TWh unserved: the first months shed load for lack of money that later months did not use.

#### COST-1: Operating Budget of the Window

\[
\Delta t \sum_{g,n,\, t \leq K} \left( c^{\text{fuel}}_{g,n} + c^{\text{maint}}_{g,n} \right) p_{g,n,t} + \frac{K \Delta t}{H_{\text{year}}} \left( Z^{\text{fix}} + Z^{\text{bat,fix}} \right) + Z^{\text{PE,fuel}}_{\leq K} - s^{\text{bud}} \leq B_w \tag{COST-1}
\]

over the window's committed steps \(t \leq K\) (the overlap tail is solved again by the next window). The left side is the money the window pays (`OPERATING_BUDGET_COSTS`); the formula shows its main terms, and the start-ups, battery maintenance, electrolyzer, converter and line-flow costs count too. \(Z^{\text{PE,fuel}}\) is the fuel bought and transported in the primary-energy block (a fuel-coupled unit pays its fuel there, not in \(c^{\text{fuel}}\)). Modelling penalties (unserved energy, reserve, inertia and N-1 shortfalls, curtailment, RE shortfall, SOC and spillage, fuel shortfall), battery degradation and the CO2 price (a transfer to the state) are not spending. The master's `budget_scope: total` budget (BUD-2) counts the same categories.

The year's budget is a stock the windows draw from, as the energy of the growth cap ([RE-2](#re-2-growth-cap-of-the-renewable-share)) and the water of a reservoir. Before the windows of a year with a budget the year is solved once as a linear program on steps of `temporal.mid_term_resolution_hours` (the mid-term schedule of [§10.3](#103-window-boundary-handling) and [HYD-7](reservoir-hydro.md#hyd-7-mid-term-schedule-rolling-horizon)), with COST-1 as one row over all its steps and \(B^{op}\) on its right side. That run gives the money \(\hat S_t\) the year spends at each step \(t\) of the dispatch (that of each of its own steps, spread evenly over the steps of the dispatch it covers). The committed steps of window \(w\), the last of them step \(k_w\) of the year, may spend what is left of the year's budget less what the schedule spends after them:

\[
B_w = \max\!\left(0,\; B^{op} - \sum_{w' < w} \left( S_{w'} - s^{\text{bud}}_{w'} \right) - \sum_{t > k_w} \hat S_t \right)
\]

with \(S_{w'}\) what an earlier window's committed steps spent. The committed steps therefore end with at least the money the schedule spends in the rest of the year. A window that spends less than the schedule leaves the rest to the next ones, and what the schedule does not spend of the year's budget is there for any window. Spending above \(B_w\) is already penalised, so it does not shrink the later windows' money again. Where the budget binds, the schedule decides in which steps the year's money goes: the months that need the most fuel get the most, and where many steps are worth the same the windows follow the steps the run chose. The steps of the look-ahead are not held to a budget.

The mid-term run has no unit commitment and no fuel supply chain, so it spends no start-up cost and, on the default daily step, the fuel of a day's mean load. With the fuel supply chain on (`enable_primary_energy`), the windows count the fuel bought and transported, which that run does not have: the budget is then not in the run, and the windows share it by demand, as they do in a year whose mid-term run does not solve (a warning says so):

\[
B_w = \max\!\left(0,\; B^{op} - \sum_{w' < w} \left( S_{w'} - s^{\text{bud}}_{w'} \right) \right) \cdot \frac{D_w}{D^{rest}_w}
\]

with \(D_w\) the demand of this window's committed steps and \(D^{rest}_w\) the demand from its start to the end of the year. A window that spends less than its share leaves the rest to the next ones and none can take from the ones after it, so a year can shed load in some windows and leave money in others.

The excess \(s^{\text{bud}} \geq 0\) (`operating_budget_excess`) costs \(\pi^{\text{bud}}\) per \$. For the budget the plan leaves, \(\pi^{\text{bud}}\) is the master's price of a \$ over the budget, `penalties.investment_budget_violation` (10 by default): a MWh above the budget costs \((1 + \pi^{\text{bud}})\,c\), so the dispatch, like the master, goes over the budget for a unit with \(c < \text{VOLL}/(1 + \pi^{\text{bud}})\) and sheds the load a dearer unit would serve. For `max_annual_operating_cost` it is `OPERATING_BUDGET_PENALTY` = 1000 \$ per \$. Above that budget a MWh from a unit with variable cost \(c\) then costs \(1001\,c\), more than shedding the load at VOLL whenever \(c > \text{VOLL}/1001\) (1 \$/MWh at a VOLL of 1000 \$/MWh, 50 \$/MWh at 50 000 \$/MWh): fuel the budget cannot pay for becomes unserved energy, as a fuel shortage would. The constant is a ratio, so the M\$ scaling of the costs leaves it unchanged; a higher one would only widen the range of the objective's coefficients. An excess remains only where the spending cannot be avoided (fixed O&M above the budget). The excess and its penalty are in the cost breakdown (`operating_budget_excess`, money already counted in fuel and O&M; `operating_budget_penalty`, a cost) and in the HDF5 `cost_breakdown/year_*` attributes, and the runner logs a warning for a year with an excess.

Earlier versions used `max_annual_system_cost`, the master's investment budget, as this cap, prorated to each window by its hours, priced at 10 × the largest variable cost, and left its penalty out of every component of the cost breakdown (whose total then exceeded the sum of its parts).

---


## 5. Degradation and Age-Based Capacity


Effective capacity decreases with unit age:

\[
\bar{P}^{\text{eff}}_{g,n} = \bar{P}_{g,n} \cdot (1 - d_g)^{\text{age}_{g,n}} \tag{DEG-1}
\]

where \(d_g\) is the annual degradation rate (`degradation_rate[n]`) and:

| Unit Type | Age Formula |
|-----------|-------------|
| Existing unit | \(\text{age} = \text{initial\_age} + (\text{year\_idx} - 1)\) |
| New investment | \(\text{age} = \text{year\_idx} - \text{investment\_year}\) |

If the remaining lifetime (\(\text{lifetime} - \text{age}\)) is zero or negative, the effective capacity is zero: the unit is retired at the end of its `life_time`, with or without degradation, as in the master problem (`generator_power_in_service`, `battery_power_limits`). The reserves, curtailment (CUR-1) and N-1 terms use the same power in service. In a `development` run the dispatch receives the master's capacity instead (retirements and life extension already applied), with no degradation and no end of life; a battery within its lifetime keeps the dispatch's own degradation (the master degrades it the same way, so both see the same MW and MWh), and past it gets the power and energy the master keeps.

The same degradation logic applies to batteries, where capacity, maximum charge power, and maximum discharge power are all degraded by the same factor:

\[
\bar{E}^{\text{eff}}_{b,n} = \bar{E}_{b,n} \cdot (1 - d_b)^{\text{age}_{b,n}}, \quad \bar{P}^{\text{ch,eff}}_{b,n} = \bar{P}^{\text{ch}}_{b,n} \cdot (1 - d_b)^{\text{age}_{b,n}} \tag{DEG-2}
\]

---


## 6. Dual Variables and Electricity Prices


In LP mode (economic dispatch or relaxed unit commitment), the shadow prices of the power balance constraints yield the locational marginal price (LMP):

\[
\pi_{n,t} = \text{dual}\left(\text{balance\_constraint}_{n,t}\right) \tag{DUAL-1}
\]

The constraint references are stored in `vars.balance_constraints[(n,t)]` during construction of either `add_demand_constraints!()` (single bus) or `add_dc_constraints!()` (multi-bus). Prices are extracted in `extract_solution()` using JuMP's `dual()` function.

!!! warning "Duals are unavailable in MIP mode"
    When the model contains binary variables (unit commitment mode), dual prices are not directly available from the solver. The model must be fixed and re-solved as an LP to obtain meaningful price signals. The conic AC relaxations also need an LP when their solver returns no duals ([Results](ac-power-flow.md#results)). A window that gets no price from any of these has NaN prices.

---


## 7. Solution Extraction


After solving, `extract_solution()` computes the following aggregate metrics:

| Metric | Formula |
|--------|---------|
| Total generation | \(\sum_{g,n,t} p_{g,n,t}\) |
| Total curtailment | \(\sum_{n,t} \text{CU}_{n,t}\) |
| Total load shedding | \(\sum_{n,t} \text{LS}_{n,t}\) |
| RE penetration | \(\sum_{g \in \mathcal{G}^{\text{RE}}} p_g / \sum_g p_g\) |
| Total CO2 | \(\sum_g e_{\text{fuel}(g)} \sum_{n,t} p_{g,n,t}\) |

---


## 8. Parameter Summary


Penalty coefficients and their YAML keys. Keys under `penalties:` belong to each system's `penalties` section; the others are system-level keys. Defaults are the schema defaults.

| Parameter | YAML key | Default | Description |
|-----------|----------|---------|-------------|
| \(C^{\text{VOLL}}\) | `penalties.loss_of_load` | 10 000 000 | Value of lost load (\$/MWh) |
| \(C^{\text{CU}}\) | `penalties.curtailment_cost` | 20 | Curtailment cost (\$/MWh) |
| \(C^{\text{r,sta}}\) | `penalties.loss_of_reserve_static` | 100 | Static reserve shortage (\$/MW per step) |
| \(C^{\text{r,dyn}}\) | `penalties.loss_of_reserve_dynamic` | 100 | Dynamic reserve shortage (\$/MW per step) |
| \(C^{\text{ine}}\) | `penalties.loss_of_inertia` | 200 | Inertia shortfall penalty |
| \(C^{\text{ev}}\) | `penalties.ev_loss` | = `loss_of_load` | Unserved EV driving energy (\$/MWh) |
| \(C^{\text{FRE}}\) | `penalties.fre_penetration_loss` | 100 | RE target shortfall (\$/MWh); 100 also when the value is 0 or less, as in the master |
| \(\pi^{\text{bud}}\) | `penalties.investment_budget_violation` | 10 | \$ per \$ the year's dispatch spends above what the plan's investment left of the annual budget (COST-1, `budget_scope: total`); 1000 for `max_annual_operating_cost` |
| \(C^{\text{CO2}}\) | `penalties.co2_cost` | 10 | Carbon price (\$/t) |
| \(C^{\text{CO2,bud}}\) | `penalties.co2_budget_violation` | 500 | CO2 budget excess (\$/t) |
| \(C^{\text{RC}}\) | `penalties.rooftop_curtailment` | 5 | Rooftop solar curtailment (\$/MWh) |
| \(\gamma^{\text{shift}}\) | `demand_shift_cost_rate` | 0.1 | Shift cost per MWh and per hour moved (\$/MWh/h) |

In a merged run of several systems each one keeps its own penalties, and its own fuel prices and emission factors, over its nodes. A shortfall that several of them share (inertia, the overload of a line or after a line outage) is priced at the highest.

!!! note "Penalty tuning"
    Penalty coefficients establish a merit order for constraint relaxation. They should be set so that \(C^{\text{VOLL}} \gg C^{\text{CU}} > C^{\text{FRE}}\) to ensure that load shedding is the last resort, curtailment is preferred to shedding, and RE targets create appropriate investment signals without dominating the objective.

---


## 9. Implementation Reference

| Julia Function | Section | File |
|----------------|---------|------|
| `create_power_system()` | Top-level model builder | `power_system.jl` |
| `build_variables!()` | All variable creation | `power_system.jl` |
| `build_objective!()` | Objective function | `power_system.jl` |
| `add_generator_constraints!()` | GEN-1 through GEN-6 | `power_system.jl` |
| `add_battery_constraints!()` | BAT-1 through BAT-9 | `power_system.jl` |
| `add_reserve_constraints!()` | RES-1 to RES-3 | `power_system.jl` |
| `add_reservoir_constraints!()` | Reservoir hydro (see [Reservoir Hydropower](reservoir-hydro.md)) | `power_system.jl` |
| `add_electrolyzer_dispatch_constraints!()` | Electrolyzer rated power and ramps | `power_system.jl` |
| `add_demand_constraints!()` | PB-1, PB-1b (single bus) | `power_system.jl` |
| `add_dc_constraints!()` | DC-1 to DC-3, PB-1b | `transmission_dc.jl` |
| `add_line_capacity_constraints!()` | DC-5 | `transmission_dc.jl` |
| `add_converter_constraints!()` | DC-6 | `transmission_dc.jl` |
| `add_curtailment_constraints!()` | CUR-1, CUR-2 | `power_system.jl` |
| `add_renewable_constraint!()` | RE-1 | `power_system.jl` |
| `add_window_re_cap!()` | RE-2 | `power_system.jl` |
| `add_co2_emissions_definition!()` | CO2-1 | `power_system.jl` |
| `add_co2_constraint!()` | CO2-2 | `power_system.jl` |
| `add_inertia_constraints!()` | INE-1 | `power_system.jl` |
| `add_ev_constraints!()` | EV-1 to EV-7 | `power_system.jl` |
| `add_sectoral_demand_constraints!()` | SEC-1, SEC-2, SHIFT-1 | `power_system.jl` |
| `add_n1_security_constraints!()` | N1-1, N1-2 | `power_system.jl` |
| `add_scopf_constraints!()` | N1-3, N1-4 | `power_system.jl` |
| `optimize_contingencies!()` | N1-3 | `contingency_limits.jl` |
| `add_operating_budget!()` | COST-1 | `power_system.jl` |
| `extract_solution()` | Solution extraction and metrics | `power_system.jl` |

---


## 10. Rolling Horizon Implementation


The full year (8760 hours) is solved as a sequence of overlapping windows rather than a single monolithic problem, reducing memory requirements and solve time by orders of magnitude.

### 10.1 Window Structure

The year is divided into windows of `rolling_horizon_hours` (default: 48) with `overlap_hours` (default: 24) of overlap:

```
Window 1: hours  1 — 48  → keep hours  1 — 24
Window 2: hours 25 — 72  → keep hours 25 — 48
Window 3: hours 49 — 96  → keep hours 49 — 72
...
```

The overlap is a look-ahead: battery SOC has no terminal value or end condition in a rolling window, so a window only stores energy for needs inside its own horizon. An overlap of at least 24 h lets each window see the next daily peak.

### 10.2 Initial Conditions

Each window (except the first) receives initial conditions from the previous window. They are indexed by bus; with `network_reduction` enabled they are mapped onto the reduced network's buses:

| State Variable | Initial Condition |
|----------------|-------------------|
| Battery SOC | Energy (MWh) at the end of the previous window's last kept hour, per battery and bus, clamped to this window's SOC bounds, `soc_min` to `soc_max` of the capacity (carried as energy, so it stays exact when the capacity is degraded) |
| Generator status (UC) | Units online in the last kept steps, as many as the longest `min_up` or `min_down`: GEN-4 applies from the last one, and what is left of the minimum times goes on in the window (GEN-5s: `min_up_seam_*`, `min_down_seam_*`; GEN-6c and GEN-6d for a plant of several units). Not carried from one year to the next |
| Generator output | Output at the last kept hour; GEN-3 applies between it and the window's first step (`ramp_up_seam_*`, `ramp_down_seam_*`) |
| Reservoir level | Water level at the end of the last kept hour |

EV fleet SOC and demand shifting are not carried: each window starts the EV fleet at its initial SOC and returns it there (EV-7).

### 10.3 Window Boundary Handling

Intermediate windows have no end-of-window SOC condition: stored energy has no value at a window's end, so the overlap (look-ahead) is what makes a window keep energy for the next day. The last window of the year carries the soft year-end floor (BAT-5), so the year cannot end with less stored energy than it started with.

Reservoirs have an end condition in every window. Before the windows of a year with a reservoir, a growth cap of the renewable share (RE-2) or an operating budget (COST-1), the year is solved once as a linear program on steps of `temporal.mid_term_resolution_hours`, daily by default (the mid-term schedule), and each window ends, look-ahead included, at or above the reservoir level that schedule has at the window's last hour: a soft minimum priced as BAT-5 ([HYD-7](reservoir-hydro.md#hyd-7-mid-term-schedule-rolling-horizon)). The year's energy under the growth cap and the money of its operating budget are handed to the windows from the same schedule (RE-2, COST-1). The time of this run is part of the year's solve time.

### 10.4 Result Stitching

Results from all windows are concatenated to form the full-year dispatch, keeping the first \(K = \) `rolling_horizon_hours` − `overlap_hours` hours of each window:

\[
\mathbf{p}^{year} = [\mathbf{p}^{w_1}_{1:K}, \mathbf{p}^{w_2}_{1:K}, \ldots, \mathbf{p}^{w_N}_{1:r}]
\]

where the last window may have fewer than \(K\) kept hours (remainder of the year).

The year's totals are stitched the same way: the objective, the cost breakdown, generation, demand, curtailment, load shedding and CO2 add up each window's first \(K\) hours only (the overlap tail is solved again by the next window). A cost term counts for the hours it belongs to; a term without an hour (investment annuities, the CO2-budget slack) counts for the window's share \(K / H_w\); a primary-energy period's purchases, shipments and non-electric use count for those of its hours among the first \(K\) (they may be taken in any hour of the period), and its slacks for the share of its hours among them; and fuel drawn from a tank is valued from the window's start to the end of hour \(K\). `n1_security_cost` is valued the same way: the objectives with and without N-1 both over the first \(K\) hours.

A window that does not solve keeps its \(K\) hours in the year: they are NaN in every hourly result, so the later hours stay at their own time, and the year's totals add up the windows that solved. The next window starts from what is still known, the stocks (batteries, reservoirs, tanks) where the last solved window's kept hours end. The state of the hour before it is unknown, so it has no ramp limit or commitment carried into its first hour. Fuel in transit keeps its arrival date, and what was due in the failed hours enters the tank in the first one. The supply quota left of a period that has ended is dropped. The year is marked infeasible (`feasible` = 0), and the results file records the windows that failed and the steps the totals cover (`failed_windows`, `dispatched_steps`, `year_steps`); the run ends with an error ([CLI](../user-guide/cli.md)). The model of the failed window is written to `logs/` for inspection.

### 10.5 Time Resolution

`resolution_hours` is an integer of at least 1, so sub-hourly steps are not supported. With \(\Delta t > 1\) each step represents \(\Delta t\) hours: energy terms in the objective and battery SOC changes are multiplied by \(\Delta t\), ramp limits allow \(\min(1, R \Delta t)\) per step, and minimum up/down times are rounded up to whole steps.

---

## References

The unit commitment formulation and rolling horizon dispatch follow the classical treatment in Wood et al. [**[31]**](../reference/bibliography.md#ref31) (Chs. 2, 4). The importance of chronological operational detail in planning models is studied by Poncelet et al. [**[26]**](../reference/bibliography.md#ref26) and Palmintier and Webster [**[25]**](../reference/bibliography.md#ref25). Battery storage modeling with cyclic SOC constraints and degradation draws on Xu et al. [**[32]**](../reference/bibliography.md#ref32). Load shedding with value of lost load (VOLL) prioritization follows the review by Schröder and Kuckshinrichs [**[33]**](../reference/bibliography.md#ref33). N-1 security reserve constraints follow Capitanescu et al. [**[34]**](../reference/bibliography.md#ref34). The optimization is formulated via JuMP [**[20]**](../reference/bibliography.md#ref20) and solved with HiGHS [**[21]**](../reference/bibliography.md#ref21) (LP/MIP) or Ipopt [**[4]**](../reference/bibliography.md#ref4) (ACOPF).

See the [full bibliography](../reference/bibliography.md) for complete citation details.
