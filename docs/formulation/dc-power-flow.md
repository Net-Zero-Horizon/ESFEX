# DC Power Flow

The DC power flow model implements network-constrained power flow as a DC-OPF written on the flows: a power balance at every bus and Kirchhoff's voltage law around every cycle of the network, the cycle-flow formulation of Hörsch et al. [**[87]**](../reference/bibliography.md#ref87) that PyPSA uses. The bus voltage angles are not variables of the model; they are computed from the flows after the solve. It is implemented in `transmission_dc.jl` and used whenever `power_flow_mode` is `dcopf` (the default) or `dcopf_ac_verify` and the system has more than one bus. The master problem and the Benders subproblems always use this formulation, whatever `power_flow_mode` says.

## Overview

The DC power flow approximation linearizes the AC power flow equations under the assumptions that:

- Voltage magnitudes are close to 1 p.u.
- Voltage angle differences across lines are small
- Line resistance is negligible compared to reactance

This yields a linear model where power flows are determined by voltage angle differences and line reactances.

## Bus vs. Node

ESFEX distinguishes between **buses** (electrical abstraction) and **nodes** (geographic locations):

| Concept | Description | Example |
|---------|-------------|---------|
| **Node** | Geographic location with coordinates | City, substation site |
| **Bus** | Electrical point in the network | HV bus, LV bus at same substation |

Each bus has a `parent_node` and carries a `demand_fraction` \(\alpha_n\) of its parent node's demand. Multiple buses can map to the same node (e.g., different voltage levels at the same substation). Buses with `role: connection` carry no demand: their \(\alpha_n\) is treated as 0, so node-level demand-side terms (demand, load shedding, EV, rooftop) do not appear at them.

## Incidence Matrix

The bus-line incidence matrix \(\mathbf{K} \in \mathbb{R}^{N \times L}\) encodes the network topology:

\[
K_{n,l} = \begin{cases}
+1 & \text{if line } l \text{ leaves bus } n \\
-1 & \text{if line } l \text{ enters bus } n \\
0 & \text{otherwise}
\end{cases}
\tag{DC-K}
\]

Built by `build_incidence_matrix()`. Every branch is oriented from its lower-index bus to its higher-index bus, so a positive flow runs from the lower to the higher bus index. Parallel lines between the same bus pair are separate columns. Transformers are appended as extra branches (see [Transformer Modeling](#transformer-modeling)).

## Constraints

### DC-1: KCL (Kirchhoff's Current Law)

Power balance at each bus \(n\) and time \(t\):

\[
\underbrace{\sum_{g} p_{g,n,t} + \sum_{b} p^{dis}_{b,n,t} + \alpha_n p^{v2g}_{i,t} + LS_{n,t} + \alpha_n P^{roof}_{i,t} + P^{conv}_{n,t}}_{\text{injection}}
- \underbrace{\left(\alpha_n D_{i,t} + p^{elz}_{n,t} + \sum_{b} p^{ch}_{b,n,t} + p^{pump}_{n,t} + \alpha_n p^{ev}_{i,t} + \alpha_n RC_{i,t}\right)}_{\text{withdrawal}}
= \sum_{l} K_{n,l} \, f_{l,t} + \sum_{l} \tfrac{1}{2} |K_{n,l}| \, P^{loss}_{l,t}
\tag{DC-1}
\]

where \(i\) is the parent node of bus \(n\), \(D_{i,t}\) the node demand, \(P^{conv}\) the net AC/DC and frequency converter injection (CONV-2), \(p^{pump}\) reservoir pumping and \(RC\) rooftop curtailment. The loss term is that of the PWL or linear loss model (LOSS-5, see [Transmission Losses](#transmission-losses)); with `loss_model: none` it is absent.

Two terms are deliberately left out of the balance:

- **Flexible demand curtailment** is not in the KCL. It enters only the objective (as a benefit) and the sectoral constraints; in the balance it would let the model remove demand at negative cost.
- **Reserves** are free capacity, not energy (see [Operational Dispatch](operational-dispatch.md)).

In the master problem the same KCL also carries the candidate technologies' output, the battery technologies' net discharge and the sectoral loss of load, passed through `extra_injections_fn`.

Implemented in `add_dc_constraints!()`.

#### DC-1b: Load Shedding Bound

Load shedding sits on the supply side of DC-1, so it is bounded by the demand on its own bus:

\[
LS_{n,t} \leq \max(\alpha_n D_{i,t},\, 0) \quad \forall n, t
\tag{DC-1b}
\]

Without the bound, `load_shed` would act as a virtual generator: shed more than a bus consumes and export the surplus. On connection buses the bound is 0. Constraint name: `max_load_shed_dc_b{n}_t{t}`. The single-bus balance and the ACOPF formulations apply the same bound.

### DC-2: Kirchhoff's Voltage Law

In the DC approximation a branch carries \(f_l = (S_{base}/x_l)\,(\theta_i - \theta_j)\). The angle differences add up to zero around any closed path, so the flows weighted by the reactances do too. The model writes this on a cycle basis of the network, without angle variables:

\[
\sum_{l \in c} \sigma_{c,l}\, \frac{K\, x_l}{S_{base}}\, f_{l,t} = 0 \quad \forall c \in \mathcal{C}_t,\; t
\tag{DC-2}
\]

where \(\mathcal{C}_t\) is a cycle basis of the branches in service at step \(t\), \(\sigma_{c,l}\) is \(+1\) when cycle \(c\) runs branch \(l\) from its first bus to its second and \(-1\) the other way, and \(x_l\) is the branch reactance in p.u. \(S_{base}\) is the system power base `ac_power_flow.base_mva` (default 100 MVA), the base the Grid Builder uses for line per-unit values. \(K = 10^5\) is a constant scale: \(x_l / S_{base}\) is the reactance on a 1 MVA base and \(10^5\) times it is the coefficient PyPSA gives the same row. Constraint name: `kvl_{c}_{t}`.

This is the cycle-flow formulation of Hörsch et al. [**[87]**](../reference/bibliography.md#ref87). It gives the flows of one equation per branch with an angle variable per bus, in a smaller problem with a narrower range of coefficients: a network of \(L\) branches, \(N\) buses and \(C\) islands has \(L - N + C\) cycle rows per step, in place of \(L + C\) rows and \(N\) variables, and the susceptances \(S_{base}/x_l\) (up to \(10^5\) MW/rad on a real network, beside coefficients of 1) are not in the matrix.

- **Cycle basis**: the first branch between each pair of buses makes a simple graph. A spanning forest of it (one tree per island) leaves out one branch per independent cycle, and that branch closes its cycle with the tree paths of its two ends. Every further branch between the same two buses (a parallel line, a transformer beside a line) is a cycle of two branches with the first one. A branch that closes no cycle has no row, so a radial network has none and a disconnected network needs nothing else.
- **Branches out of service**: a line or transformer whose scheduled-outage factor \(o_{l,t}\) is 0 is open at that step: it carries nothing (DC-3) and is in no cycle, so the paths around it carry what their own reactances and capacities allow. A derated branch (\(0 < o_{l,t} < 1\)) stays in the cycles. Each distinct set of branches in service over the horizon has its own cycle basis.
- **Parallel circuits**: `capacity_mw`, `reactance_pu` and `resistance_pu` describe the whole line, all its `num_circuits` circuits together; the model uses them as given and does not rescale them by the circuit count. A line of two 300 MW circuits of 0.1 p.u. each is written `capacity_mw: 600`, `reactance_pu: 0.05`, `num_circuits: 2` (this is what the Grid Builder writes).
- **Missing reactance**: a line without `reactance_pu` gets `length_km × reactance_per_km / Z_base / num_circuits` (the per-km value is that of one circuit), with \(Z_{base} = V^2 / S_{base}\) and \(V\) the line's `voltage_kv` (else `dc_power_flow.voltage_level_kv`); 0.01 p.u. / `num_circuits` when it has no length. A reactance \(\leq 0\) is replaced by 0.01 p.u.
- **Negligible lines**: a branch with capacity below 0.1 MW has its flow fixed to zero (`flow_zero_{l}_{t}`) and is in no cycle, unless investment can expand it.
- **Candidate corridors**: a corridor of 0 MW that the master problem can build, such as a development-zone link, is a link until it exists: it carries what is built on it (DC-1 and DC-3) and is in no cycle. In the cycles with its reactance, an unbuilt candidate that closes a cycle with existing lines would hold the flows of the path between its two ends to a zero sum, as a line that is there with no capacity. This is the hybrid model of transmission expansion planning [**[88]**](../reference/bibliography.md#ref88): the existing network obeys both of Kirchhoff's laws, the candidates the first one. Once built, the corridor is a line with its reactance in the dispatch and in the later masters of a myopic run; the master that builds it does not tie its flow to its reactance. A line that exists and that investment reinforces stays in the cycles, with the reactance it has.
- **DC lines**: a line with `current_type: DC` is a link too, built or not: its converters set its flow, which DC-1 and DC-3 and its losses bound, and it is in no cycle, as PyPSA models HVDC with its `Link`. The master holds the DC lines between two nodes apart from their AC lines.

### DC-3: Line Capacity

Each branch has a thermal limit:

\[
-\bar{F}_{l} \cdot o_{l,t} \leq f_{l,t} \leq \bar{F}_{l} \cdot o_{l,t} \quad \forall l, t
\tag{DC-3}
\]

where \(o_{l,t} \in [0, 1]\) is the deterministic scheduled-outage factor of the line or transformer (1 when no outage is scheduled; see [Scheduled Interruptions](../user-guide/scheduled-interruptions.md)) and \(\bar{F}_l\) is the transfer capacity, which may include investment:

\[
\bar{F}_l = F^{base}_l + I^{tr}_{l}
\]

In the master problem \(I^{tr}_l\) is the line's share of the cumulative investment on its corridor: the lines between the same two buses split it in proportion to their capacity, equally when they have none, and the transformers of a pair with no line split it by rating ([Capacity Expansion](capacity-expansion.md), CUM-4). The dispatch never builds lines. The capacity constraints are `line_cap_pos_l{ℓ}_t{t}` and `line_cap_neg_l{ℓ}_t{t}`.

Implemented in `add_line_capacity_constraints!()`.

#### Limits on a group of lines

An operator limits the exchange between two areas below the sum of the ratings of the lines that join them, for stability or for the loss of one of them. Each entry \(k\) of [`transmission_interfaces`](../reference/config-reference.md#transmissioninterfaceconfig) names a set \(\mathcal{L}_k\) of lines and transformers with the direction \(\sigma_{k,l} = \pm 1\) in which each one counts:

\[
-\left(R_k + \sum_{l \in \mathcal{L}_k} I^{tr}_l\right) \leq \sum_{l \in \mathcal{L}_k} \sigma_{k,l}\, f_{l,t} \leq L_k + \sum_{l \in \mathcal{L}_k} I^{tr}_l \quad \forall k, t
\tag{DC-3b}
\]

with \(L_k\) = `limit_mw` and \(R_k\) = `reverse_limit_mw`. What the master builds on the group's lines raises both limits by as much, and the dispatch of the following years has the raised ones. The constraints are `interface_max_i{k}_t{t}` and `interface_min_i{k}_t{t}`.

The master of a system with several buses per node has one link per pair of nodes. A group there holds the links its lines are part of. A line between the same two nodes that the group does not name adds its capacity to both limits, and so does a member inside one node, because the master cannot tell their flow apart.

- Every `power_flow_mode` has these limits. The AC-OPF modes put them on the active power in the middle of each branch.
- They bound the flow before any contingency: N-1 and SCOPF check the flow after an outage against the ratings of the lines, not against the group's limit.
- The master's capacity adequacy counts what a node can import over its lines by their ratings, without the group limits.
- `solver_method: benders` does not have them: the run stops with an error.

Implemented in `add_interface_constraints!()`.

### DC-4: Voltage Angles

The bus voltage angles are a result: they are computed from the flows of the solved model. Along every branch in service, from 0 at the reference bus of each island \(c\):

\[
\theta_{j,t} = \theta_{i,t} - \frac{x_l}{S_{base}}\, f_{l,t} \quad \forall l = (i,j),\; t,
\qquad \theta_{n^{ref}_c,t} = 0 \quad \forall c, t
\tag{DC-4}
\]

The island that contains `dc_power_flow.slack_bus` (0-indexed, default 0) uses that bus; every other island uses its lowest-numbered bus, and an isolated bus has angle 0. The islands are those of the branches in service at the step, so a part of the network cut off by an outage starts again from 0. DC-2 makes the angle of a bus the same along any path. The angles go to the `voltage_angle` result and start the AC power flow check; they have no bounds.

!!! note "No angle-difference limits in the DC model"
    The DC formulation has no limit on \(|\theta_i - \theta_j|\). With \(f = (S_{base}/x)\,\Delta\theta\), such a limit caps the flow at \((S_{base}/x)\,\theta^{max}\), which for many lines is far below the thermal rating. Flows are limited by DC-3 only. `dc_power_flow.max_angle_diff_deg` is used by the ACOPF formulations (see [AC Optimal Power Flow](ac-power-flow.md)).

## Converter Constraints

### AC/DC Converters

AC/DC converters (VSC or LCC type) carry power between an AC bus (`from`) and a DC bus (`to`) with directional efficiency. Each converter \(c\) has a rectifying flow \(p^{rect}_{c,t} \geq 0\) (AC→DC, `acdc_rectify`) and an inverting flow \(p^{inv}_{c,t} \geq 0\) (DC→AC, `acdc_invert`):

\[
p^{rect}_{c,t} + p^{inv}_{c,t} \leq S^{conv}_c \cdot o_{c,t}
\tag{CONV-1}
\]

\[
P^{conv}_{\text{AC bus},t} = -p^{rect}_{c,t} + \eta^{inv}_c \, p^{inv}_{c,t}, \qquad
P^{conv}_{\text{DC bus},t} = \eta^{rect}_c \, p^{rect}_{c,t} - p^{inv}_{c,t}
\tag{CONV-2}
\]

where \(S^{conv}_c\) is `rated_power_mva` and \(o_{c,t}\) the scheduled-outage factor. Converter capacity is not an investment variable of the dispatch (the master problem can build it).

### Frequency Converters

Frequency converters connect networks of different frequencies (e.g., 50 Hz to 60 Hz) in the same way, with flows `freq_a_to_b` and `freq_b_to_a`, efficiencies per direction, and

\[
p^{a \to b}_{c,t} + p^{b \to a}_{c,t} \leq S^{conv}_c \cdot o_{c,t}
\tag{FREQ-1}
\]

Both converter types add `variable_cost` × throughput to the objective.

**Minimum power.** When the dispatch runs unit commitment (`unit_commitment` mode, or `use_uc_in_dispatch`), a converter with `min_power_mva` \(\underline{S}_c > 0\) is either off or carries at least \(\underline{S}_c\) in one direction. Binaries \(u^{f}_{c,t}, u^{b}_{c,t} \in \{0, 1\}\) per direction (`acdc_on_rectify`/`acdc_on_invert`, `freq_on_a_to_b`/`freq_on_b_to_a`) give

\[
u^{f}_{c,t} + u^{b}_{c,t} \leq 1, \qquad
\underline{S}_c \, u^{f}_{c,t} \leq p^{f}_{c,t} \leq S^{conv}_c \, o_{c,t} \, u^{f}_{c,t}, \qquad
\underline{S}_c \, u^{b}_{c,t} \leq p^{b}_{c,t} \leq S^{conv}_c \, o_{c,t} \, u^{b}_{c,t}
\tag{CONV-3}
\]

with \(p^{f}, p^{b}\) the two flows (rectify/invert, A→B/B→A). For the energy prices the binaries are fixed at their optimum with the generators' commitment and the LP re-solved. Economic dispatch and the master problem (LP) ignore `min_power_mva`. Implemented in `add_converter_constraints!()`.

## Transformer Modeling

Transformers are modeled as additional branches appended to the line set:

- **Resistance**: `resistance_pu`, or `losses_fraction × impedance_pu` when not given
- **Reactance**: \(x = \sqrt{z^2 - r^2}\) from `impedance_pu` and the resistance
- **Capacity**: thermal limit from `rated_power_mva`
- **Tap ratio**: not modeled in the DC approximation

Self-loop transformers (both ends at the same bus) are skipped.

## Transmission Losses

ESFEX supports three transmission loss models, selected via `dc_power_flow.loss_model`:

| Mode | Key | Description |
|------|-----|-------------|
| Lossless | `"none"` | No transmission losses |
| Linear | `"linear"` | A constant fraction \(\lambda_l\) of the flow is lost |
| Piecewise linear | `"pwl"` | PWL approximation of quadratic \(I^2R\) losses (default) |

The loss coefficient of a branch is its per-unit series resistance \(R_l\): `resistance_pu` for lines (0 when not given, i.e. lossless) and the transformer resistance above for transformers.

The master problem's representative days and the Benders subproblems use the same `loss_model` and, for `pwl`, the same breakpoints (LOSS-BP, `pwl_loss_tolerance_mw`). Their network has one link per connected node pair (from `nodes_connections`). The link's reactance and resistance are those of the bus-level lines joining the two nodes in parallel, the resistance weighted by how the flow splits between them:

\[
X^{link}_{ij} = \Big(\sum_k 1/X_k\Big)^{-1}, \qquad R^{link}_{ij} = \sum_{k} R_k \, s_k^2, \qquad s_k = \frac{1/X_k}{\sum_{m} 1/X_m}
\]

with \(R_k\), \(X_k\) those of each whole line. A node pair with no bus-level lines between them gets a lossless link whose reactance is derived from its `fuel_transport_distances` entry and `voltage_level_kv` (0.01 p.u. without a distance).

### Linear Model

The linear model is the PWL model below with one segment of slope \(\lambda_l = R_l\) (clamped to \([0, 1]\)):

\[
P^{loss}_{l,t} = \lambda_l \left( f^{+}_{l,t} + f^{-}_{l,t} \right)
\]

so a fraction \(\lambda_l\) of the flow is lost whichever way it runs, half at each end (LOSS-5). Unlike the quadratic model, the loss fraction does not grow with the flow.

### Physical Model

Real power losses on a branch follow the quadratic relationship:

\[
P^{loss}_l(f) = R_l \cdot \frac{f_l^2}{S_{base}} \tag{LOSS-PHYS}
\]

with \(f_l\) in MW and \(R_l\) in p.u. The coefficient is clamped at \(R_l \leq 50\) as a guard against bad data. Direct inclusion of the quadratic term would make the problem a QP. Instead, a piecewise linear (PWL) approximation keeps it an LP.

### PWL Approximation

The quadratic loss curve is approximated by \(N_l\) linear segments over the flow range \([0, F^{base}_l]\), with breakpoints \(0 = f_0 < f_1 < \cdots < f_{N_l} = F^{base}_l\). The slope of the \(k\)-th segment (\(k = 1, \ldots, N_l\)) is the secant of the quadratic between breakpoints \(f_{k-1}\) and \(f_k\):

\[
m_k = \frac{R_l \cdot (f_{k-1} + f_k)}{S_{base}} \tag{LOSS-SLOPE}
\]

so the PWL loss is exact at every breakpoint and above the curve between them, by at most \(r_l (f_k - f_{k-1})^2 / 4\) in the middle of a segment (\(r_l = R_l / S_{base}\), in 1/MW).

**Breakpoints by error tolerance** (`pwl_loss_tolerance_mw`, default 0.01 MW), in the dispatch, the master problem and Benders. The breakpoints are placed as PyPSA places its loss secants (`define_secant_loss_constraints`): each segment stays within the tolerance \(\varepsilon\) of the curve, or within 10 % of it once that is wider:

\[
f_1 = 2 \sqrt{\varepsilon / r_l}, \qquad f_k = f_{k-1} \cdot \max\!\left(\frac{k}{k-1},\; 1 + 2\left(0.1 + \sqrt{0.1 + 0.1^2}\right)\right) \tag{LOSS-BP}
\]

that is, segments of equal width \(f_1\) at low flow and widths growing by a factor of 1.86 at high flow, until \(F^{base}_l\), which ends the last segment. A line has at most 20 segments (the last one then reaches \(F^{base}_l\), wider than the tolerance); a line whose capacity is below \(f_1\) has one. The number of segments therefore differs between lines: about 7 per direction on a 200 MW line with \(R = 0.1\) p.u., 1 on a short, lightly loaded one. With \(N\) equal segments instead, the first one runs from 0 to \(F^{base}_l / N\) and loses \(r_l F^{base}_l / N\) per MW: most island lines carry less than a third of their rating, where that is proportional to the flow, not to its square. On the 48-hour unit-commitment windows of the Caribbean systems, three equal segments (the previous default `pwl_loss_segments: 3`) overstated the line losses by 38 % (Jamaica) to 126 % (Dominican Republic) against \(r_l f^2\) of their own flows, and Cuba, short of generation, shed 1,029 MWh (1 % of its demand) more than with breakpoints at 0.01 MW (within 6 % of \(r_l f^2\), for 17 % more columns and the same solve time). PyPSA's default tolerance of 1 MW is too coarse for these networks: \(f_1\) then exceeds the capacity of half of their lines or more, and on such a line PyPSA's single secant overstates the loss beyond the cap it puts on it (\(r_l (F^{base}_l)^2\), the loss at full flow), so the flow is cut back: a 50 MW line (\(r = 10^{-4}\)/MW) carried 12.6 MW of a 40 MW load in PyPSA 1.1.2 itself.

The master problem and Benders used two equal segments (`pwl_loss_segments_master: 2`), with the same defect, larger: in one-year masters of Jamaica, the Dominican Republic and Cuba with candidate PV, wind, engines and batteries, they overstated the line losses by 80 %, 271 % and 930 % against \(r_l f^2\) of their own flows, and by 1,002 % in Cuba's five-year master. With breakpoints at 0.01 MW the excess is 8 % to 36 %, the larger figures in Cuba, whose master's lines carry little: 0.01 to 0.015 MW of loss per line and step on average, of which 0.004 to 0.005 MW too much. The Dominican Republic's master built 30 MW (3 %) less PV; Cuba's five-year master 78 MW less PV, 39 MW more wind and 21 MW less battery power. Its barrier took about as long per solve (2,946 s against 3,194 s for the first one), but the loss repair took one more round, 7,941 s against 5,713 s in all.

Since \(m_1 < m_2 < \cdots < m_{N_l}\), the PWL approximation is **convex**: while energy has a positive value, a cost-minimizing LP fills lower-slope segments first and runs one direction only, so no binary variables are needed. When energy is worth less than nothing at some bus (surplus renewables whose curtailment has a cost, a binding curtailment limit or RE target), it does not: see [Exact losses](#exact-losses). Branches with \(R_l = 0\), or with a capacity below 0.1 MW that investment cannot expand, are lossless (`ploss_{l}_{t}` fixed to 0). A PWL branch with zero base capacity is lossless too, since its segments have zero width; with the linear model it loses \(\lambda_l\) of its flow like any other branch.

### Flow Decomposition

Because losses depend on the magnitude of flow (not its direction), each line flow is decomposed into positive and negative components (`fpos_{l}_{t}`, `fneg_{l}_{t}`):

\[
f_{l,t} = f^{+}_{l,t} - f^{-}_{l,t}, \qquad f^{+}_{l,t}, f^{-}_{l,t} \geq 0 \tag{LOSS-1}
\]

Each direction is further decomposed into \(N_l\) segment variables (`dp_{l}_{k}_{t}`, `dn_{l}_{k}_{t}`):

\[
f^{+}_{l,t} = \sum_{k=1}^{N_l} \delta^{+}_{l,k,t}, \qquad f^{-}_{l,t} = \sum_{k=1}^{N_l} \delta^{-}_{l,k,t} \tag{LOSS-2}
\]

with segment width bounds:

\[
0 \leq \delta^{+}_{l,k,t} \leq f_k - f_{k-1}, \qquad 0 \leq \delta^{-}_{l,k,t} \leq f_k - f_{k-1} \tag{LOSS-3}
\]

The segments span the base capacity \(F^{base}_l\). On a line that investment can expand (master problem and Benders), the last segment also spans the most capacity the corridor can gain by that year (the upper bounds of its investment variables; in the master only when that is above 0), so flow can use the built capacity at the last slope \(m_{N_l}\); it has no upper bound only when the investment has none (and, in Benders, on every corridor with an investment variable). The master used to leave the last segment open on every line with a corridor variable, even one whose `transference_invest_max` is 0: \(f^+\) and \(f^-\) could then grow together, and on Cuba's masters (no line may be built) the barrier iterates ran to \(10^6\) MW and the solve ended `NUMERICAL_ERROR`.

### PWL Loss Computation

The total loss on each line is the sum of segment contributions from both directions:

\[
P^{loss}_{l,t} = \sum_{k=1}^{N_l} m_k \cdot \left( \delta^{+}_{l,k,t} + \delta^{-}_{l,k,t} \right) \tag{LOSS-4}
\]

### Half-Loss Split KCL

Losses are allocated equally between the two endpoint buses of each line. The flow side of DC-1 becomes:

\[
\text{net\_inj}_{n,t} = \sum_{l} \left( K_{n,l} \cdot f_{l,t} + \frac{1}{2} \cdot |K_{n,l}| \cdot P^{loss}_{l,t} \right) \tag{LOSS-5}
\]

The \(+\) sign makes the loss a withdrawal: each end supplies its share of the flow plus half of the line's loss. \(|K_{n,l}|\) charges both endpoint buses regardless of flow direction.

### Exact Losses

LOSS-1 to LOSS-4 allow \(\delta^{+}\) and \(\delta^{-}\) to be positive together, and a steep segment to fill before a flat one. Both raise \(P^{loss}\) above the PWL loss of the net flow \(|f_{l,t}|\), so the LP can discard energy on any lossy line, up to twice its full-flow loss, at no cost. It does so whenever discarding energy pays: curtailment has a cost (`curtailment_cost`), a curtailment limit binds, or an RE target counts renewable output that is then lost. Surplus renewable energy then disappears as "losses" instead of being curtailed. No LP formulation can forbid this, because the set \(\{P^{loss} = \text{PWL}(|f|)\}\) is not convex.

Every solve of a model with PWL or linear losses (the dispatch, the master problem, the Benders subproblems, MGA) is therefore repaired:

1. Solve with LOSS-1 to LOSS-4.
2. At each step where some branch loses more than \(\text{PWL}(|f_{l,t}|)\) (beyond 0.001 MW), every lossy branch of that step is linearised: its flow is held in the direction it had (\(\delta^{-} = 0\) or \(\delta^{+} = 0\)), and its loss becomes \(P^{loss}_{l,t} = \alpha_{l,t} \, |f_{l,t}|\), with \(\alpha_{l,t} = \text{PWL}(|f^{*}|)/|f^{*}|\) the PWL secant at the flow \(f^{*}\) just found (\(m_1\) at zero flow). The flow runs on the first segment of its direction (the others are fixed at 0: at the same \(\alpha\) they would only be copies of it). A loss that is linear in the flow cannot be inflated.
3. Solve again. \(\alpha\) follows the new flow until each linearised loss is within 2 % (or 0.1 MW) of the PWL loss of its flow, at most twice per branch-step (a flow that keeps moving with \(\alpha\) keeps its second value). Steps that now over-lose are linearised too. A round that would only update \(\alpha\) (no step over-loses) is not run when the linearised losses together miss the PWL losses of their flows by at most 0.1 % of all line losses: the losses are then settled.
4. Direction check (off in ESFEX 0.4: on Cuba's master it took the repair from 3 rounds to 19 and the master 2.5 to 10 times longer). Step 2 holds each branch in the direction the over-losing solve gave it, and that direction is arbitrary where the solve was discarding energy: Cuba's one-year master ended 4.4 % apart under two Gurobi methods, whose first solves differed only in which of their equal-cost points they returned. Once the losses are settled, a held branch-step whose flow sits at zero (within 0.001 MW) is checked: the first segment of the other direction, held at 0, is exactly the PWL model's first segment that way (slope \(m_1\), nothing flowing the held way), so its reduced cost is how the objective of the exact-loss model changes as the flow starts to reverse. When it is negative and worth more than \(10^{-7}\) of the objective over that segment's width, the branch-step is released back to LOSS-1 to LOSS-4 and the repair goes on from step 2; if its step over-loses again, it is held in the direction its reduced cost asked for. Every such branch-step is released at once. (Each reduced cost holds for one branch moving, the others adjusting; releasing only the best branch of each step converged far more slowly on Cuba's master, about 190 releases per cycle against 2377 and then fewer, and was still 2 % above after 30 rounds.) A branch-step is released at most twice per solve, and the repair runs at most 8 rounds. It ends on the settled round of lowest objective: when a later round ends higher, or still over-losing at the round limit, that round's model is solved again. A held flow above zero is a local optimum of its direction and is not checked, so the result can still depend on the first solve, much less. The check needs duals: a MIP (unit commitment) or a solve without duals skips it (a DEBUG note). Barrier without crossover has duals.

Each re-solve uses the LP method of the first solve. Gurobi and CPLEX restart a changed LP from the previous basis with simplex whatever `Method` (`CPXPARAM_LPMethod`) says; on a large master that barrier solves in a few minutes, that simplex can run for an hour. Unless the method is simplex, the re-solves ignore the previous basis (Gurobi `LPWarmStart = 0`, CPLEX `CPXPARAM_Advance = 0`, set back afterwards). Other solvers re-solve as they do.

Steps without over-loss keep the PWL model and its marginal losses. The surplus is curtailed (at `curtailment_cost`, within `max_curtailment_ratio` in the master), stored or not generated, and curtailment is reported. Each solve starts again from the PWL model, so a model solved again after a change (Benders iterations, MGA, NPV retirement) is repaired for its new solution. The model stays an LP (or the MIP it was): a step costs one more solve per round, and only when some branch over-loses. If a repaired solve has no solution (losing energy on the lines was the only way to balance the model), the PWL solution is kept and a warning is logged. The master's annual curtailment limit no longer causes this: curtailment above it is priced ([Capacity Expansion](capacity-expansion.md#836-annual-curtailment-limit)).

A re-solve can also end with a point that is feasible but not optimal: Gurobi's barrier stalls short of its tolerances and returns its best iterate (`SUBOPTIMAL`, which JuMP reports as `LOCALLY_SOLVED`). Such a point does not steer another round: without crossover it is an interior point, so lines the optimum leaves alone can carry flow both ways and look over-losing (Cuba's 2037 master: 85 steps "over-losing" by 376 MW·step at the stalled point of a round that had only updated \(\alpha\), none at the optimum of the same model). In a master and in a dispatch window, every solve of the repair that ends `NUMERICAL_ERROR` or `LOCALLY_SOLVED` is first repeated once with Gurobi's homogeneous barrier (`BarHomogeneous = 1`, see [Solver Guide](../user-guide/solver-guide.md#numerical-trouble-in-a-master-problem)). If a re-solve is still not optimal (at once with a solver without retry parameters), the round is undone and the model of the round before, whose solve was optimal, is solved again and kept; a warning gives the status and how far that round's losses are from the PWL losses of their flows. A master takes only an optimal plan; a dispatch window whose first solve is still `LOCALLY_SOLVED` after the retry keeps that feasible point, with a WARNING naming the window. Earlier versions repaired the dispatch from such a point, without a retry.

#### Bounds of the repair

Every lossy line-step can carry the PWL loss of its net flow, so each point of the model with exact PWL losses (\(P^{loss}_{l,t} = \text{PWL}(|f_{l,t}|)\), segments filled in order in one direction) is a point of LOSS-1 to LOSS-4. The first solve is therefore a relaxation of the exact-loss model and its objective a lower bound of that model's optimum (for a MIP, up to the MIP gap of the solve). It bounds the exact-PWL-loss model only, not the quadratic losses the PWL segments approximate. The repaired solve is a point of the exact-loss model, up to the 2 % (or 0.1 MW) tolerance of the linearised losses, so its objective is an upper bound. The repair records both, their gap \((z^{rep} - z^{PWL}) / |z^{rep}|\), the rounds, the branch-steps held in one direction at the end and the releases of step 4 (`loss_repair_bounds`). The runner logs them at INFO when the gap exceeds 0.1 %, at DEBUG otherwise: once per master solve, and once per dispatch year with the windows summed and the largest window gap. They are written to the year's scenario attributes in the HDF5 (`master_loss_repair_*`, `dispatch_loss_repair_*`; see the [HDF5 Output Schema](../reference/hdf5-output-schema.md#attributes-per-year-metadata)). A large gap says how much energy the lines discarded in the first solve, not how far the repaired plan is from the optimum: Cuba's one-year master with 8 GW of PV has a PWL objective of 1.53 G\$ and a repaired one of 5.77 G\$ (a 73 % gap), because the lines discarded most of the surplus PV in the first solve.

The dispatch's losses are in the results: per node and step (`line_losses`, half of each line's loss at each end) and per year (`transmission_losses`, MWh); see the [HDF5 Output Schema](../reference/hdf5-output-schema.md#network-data).

### Configuration

| Parameter | Default | Description |
|-----------|---------|-------------|
| `loss_model` | `"pwl"` | Loss model selection: `"none"`, `"linear"`, or `"pwl"` |
| `pwl_loss_tolerance_mw` | 0.01 | Error tolerance (MW) of the PWL segments (LOSS-BP) of the dispatch, the master problem and the Benders subproblems; at most 20 segments per line |

A smaller tolerance improves accuracy but adds variables and constraints. On the Caribbean 48-hour windows, 0.1 MW kept the losses within 17–30 % of \(r_l f^2\) and 0.01 MW within 6–9 %; in Cuba's one-year master, 0.1 MW still overstated them by 194 %. That master solved in 22 s with 0.1 MW or two equal segments and in 53 s with 0.01 MW, whose barrier factor was five times larger there; in the five-year master and those of Jamaica and the Dominican Republic it was not. `pwl_loss_segments` and `pwl_loss_segments_master` (equal segments in the dispatch and in the master) were removed: a configuration that still sets them is read with a warning and the keys are ignored.

## Power Balance: Single Bus vs. Multi-Bus

| Network Size | Model | Function |
|-------------|-------|----------|
| 1 bus | Simple power balance (PB-1) | `add_demand_constraints!()` |
| 2+ buses | DC power flow (DC-1 through DC-3) | `add_dc_constraints!()` |

The model selects the formulation from `network.num_buses`.

## Inter-System Links

When several systems are coupled by inter-system links (`meta_network.systems_links`), the runner merges all systems into one network before building the models. Each connection of a `link_type: transmission` link (the default) becomes an ordinary transmission line with:

- its two ends at the buses its `endpoints` name, or at the first bus of the node on a side that names none
- capacity `existing_capacity_MW`
- length `distance_km`
- `reactance_pu` and `resistance_pu` when given (otherwise the usual defaults for lines)
- `voltage_kv`, `reactance_per_km`, `susceptance_pu`, `num_circuits`, `line_type`, `frequency_hz` and `current_type`, when given

The link then follows DC-1 to DC-3 and the configured loss model like any other line of the merged network; with `current_type: DC` it is a controlled link, outside DC-2, whether its buses are AC (an HVDC link with its converters) or DC. Its investment has its own cost, `investment_cost_per_MW`, and its own limit, `max_investment_MW`: the `transference_invest_*` of its two nodes are those of the nodes' other lines. A link of 0 MW with a limit above 0 is a candidate the master can build. Links between the same two nodes add their capacities and their limits, and the master, which decides one amount per pair of nodes, charges the highest of their costs (with a warning when they differ). `loss_factor` is not used by this path. `cost_per_mw_km` is the link's flow cost: the master problem ([Capacity Expansion](capacity-expansion.md), §8.3.9) and the dispatch charge `distance_km` × `cost_per_mw_km` per MWh it carries, in either direction. In the dispatch it is the line's `flow_cost` \(c^{\text{flow}}_l\), charged as \(\Delta t \sum_t c^{\text{flow}}_l a_{l,t}\) with \(a_{l,t} \geq \pm f_{l,t}\) (`line_flow_abs_l*_t*_pos/neg`, `add_line_flow_costs!`) and reported as `line_flow_cost` in the cost breakdown.

A `link_type: fuel_route` link is not part of the electrical network: its connections become primary-energy fuel transport routes for its `fuel` (see [Inter-System Links](../gui/inter-system-links.md#how-links-enter-the-model) for the field mapping).

A merged system without `transmission_lines_geo` keeps its internal network: each node pair connected in `nodes_connections` becomes a line between the first buses of the two nodes, with that capacity, the `fuel_transport_distances` entry as length and the adjacency defaults (X from the length, R = 0.1 × X). Systems with lines use only their lines.

```yaml
meta_network:
  systems: ["SystemA", "SystemB"]
  systems_links:
    - systems: ["SystemA", "SystemB"]
      connections: [[0, 1]]  # Node pairs (node of SystemA, node of SystemB)
      existing_capacity_MW: [500.0]
      max_investment_MW: [500.0]
      investment_cost_per_MW: [1000000.0]
      # loss_factor is for fuel_route links only (optional here)
      reactance_pu: [0.01]
      resistance_pu: [0.001]
      distance_km: [100.0]
      cost_per_mw_km: [0.01]     # Flow cost, $ per MWh and km
```

---


## N-1 Security-Constrained DC Power Flow

When `n1_security.enabled: true` and the run's `simulation_mode` is in `n1_security.apply_to_modes` (default: `development` and `unit_commitment`), the operational dispatch adds N-1 security constraints. The list holds simulation modes, not the dispatch formulation: the windows of a development run get N-1 when `development` is listed, whether they are solved as economic dispatch or, with `master_problem.use_uc_in_dispatch`, as unit commitment. They are not applied in the master problem or in Benders. They act on the DC flow variables, so with an `acopf_*` mode only the generation part applies.

With `scopf_enabled: false` (default) the constraints are preventive; with `scopf_enabled: true` they are replaced by the SCOPF constraints below. Both are soft: every shortfall or overload is a slack priced at `penalties.loss_of_reserve_static`.

### Critical Elements

- **Transmission lines**: every transmission line (all its circuits together: the outage of a line takes out all of them) with capacity \(C_l = \) `capacity_mw` \(> 0\). No loading threshold is applied. Transformers are not included.
- **Largest generator**: the (generator, bus) pair with the largest `rated_power`, chosen once from the configured ratings, independently of commitment, output or investment. In a merged multi-system run each original system has its own (see below).

### Preventive N-1 (soft)

#### N1-1: Generation

If the largest unit \((g^*, n^*)\) trips, the headroom of the rest must cover its output:

\[
H^{N1}_t + s^{gen}_t \geq p_{g^*,n^*,t} \quad \forall t
\tag{N1-1}
\]

where \(H^{N1}_t\) is the system-wide headroom of reservable non-renewable units other than \((g^*, n^*)\) (online units only in unit commitment) plus battery headroom, as in the reserve constraints of the [operational dispatch](operational-dispatch.md). Constraint `n1_gen_reserve_system_t{t}`, shortfall `n1_gen_reserve_system_shortfall_t{t}`. In a merged multi-system run N1-1 holds per original system, like the reserves: each system's largest unit, covered by that system's headroom only (`n1_gen_reserve_system_s{k}_t{t}` for system \(k\)). The N-1 generation dual reported per step is the sum over the systems.

#### N1-2: Transmission

Each critical line keeps a share of its capacity free for post-contingency flows:

\[
-\rho^{post} C_l - s^{tr}_{l,t} \leq f_{l,t} \leq \rho^{post} C_l + s^{tr}_{l,t} \quad \forall l, t
\tag{N1-2}
\]

where \(\rho^{post}\) is `transmission_reserve_factor` (default 0.70) and \(f_{l,t}\) the flow of that physical line. Constraints `n1_trans_reserve_l{l}_t{t}_pos` / `_neg`, slack `n1_trans_over_l{l}_t{t}`.

Both slacks are priced at `penalties.loss_of_reserve_static` per MW and time step and reported as `n1_security_shortfall_cost`, so an insecure fleet or network shows up as a cost instead of an infeasible model.

With `generation_reserve_type: percentage` the requirement of N1-1 is `generation_reserve_percentage` × the system's total demand of the step instead of the largest unit's output, and no unit is excluded from the headroom.

`critical_line_threshold`, `contingency_depth`, `redistribution_mode`, `pi_screening_threshold`, `transformer_contingencies` and `battery_contingencies` only configure the post-hoc contingency analysis of the Studio's single-line diagram.

### PTDF Matrix Construction

The PTDF (Power Transfer Distribution Factor) matrix is computed from the susceptances of the branches, lines and transformers:

\[
\text{PTDF} = \mathbf{B}_f \cdot \mathbf{B}^{-1}_{bus}
\]

where:
- \(\mathbf{B}_{bus}\) is the bus susceptance matrix with \(b_l = 1/X_l\) (\(X_l\) the reactance of the whole line, or of the transformer)
- \(\mathbf{B}_f\) is the branch-bus susceptance matrix

One bus per island is grounded before the inversion. The branches are those of the DC flow itself, in service at each step: a line or transformer out for scheduled maintenance is not in \(\mathbf{B}_{bus}\) for those steps, so each distinct set of branches in service has its own factors (`outage_factors`). A DC line follows no injection: it is not in \(\mathbf{B}_{bus}\) and its PTDF row is 0.

### LODF-Based Contingency Analysis

Line Outage Distribution Factors (LODFs) give the post-contingency flows without rebuilding the B-matrix:

\[
\text{LODF}_{l,k} = \frac{\text{PTDF}_{l,\text{from}_k} - \text{PTDF}_{l,\text{to}_k}}{1 - (\text{PTDF}_{k,\text{from}_k} - \text{PTDF}_{k,\text{to}_k})}
\tag{LODF}
\]

When a DC line \(k\) trips, the denominator is 1 and the AC branches between its two ends take its flow. If no AC path joins them, none can, and its column is 0, as for a radial branch.

Post-contingency flow on branch \(l\) when branch \(k\) trips:

\[
f_l^{(k)} = f_l + \text{LODF}_{l,k} \cdot f_k
\]

A radial branch is in no cycle of the network (denominator 0): nothing can take its flow and its LODF column is 0. The Python `ContingencyAnalyzer` uses LODF for `analyze_line_loss_fast()`, while the Julia SCOPF writes its outage constraints with them.

### Security-Constrained OPF (SCOPF)

When `scopf_enabled: true`, the preventive constraints are replaced by:

**Branch outages** (if `transmission_enabled`): for every pair of branches \(l \neq k\), lines and transformers alike, with capacity and \(|\text{LODF}_{l,k}| \geq 10^{-6}\),

\[
-C_{l,t} - o_{l,t} \leq f_{l,t} + \text{LODF}_{l,k,t} \cdot f_{k,t} \leq C_{l,t} + o_{l,t} \quad \forall t
\tag{SCOPF-1}
\]

with \(C_{l,t}\) the capacity (`capacity_mw` of a line, `rated_power_mva` of a transformer, × its scheduled outage factor), \(\text{LODF}_{l,k,t}\) the factor of the branches in service at step \(t\), \(f\) the flow of each branch from its lower-numbered bus to the higher, and \(o_{l,t} \geq 0\) the worst post-contingency overload of branch \(l\) over all outages (`scopf_over_l{l}_t{t}`). A transformer is limited after the outage of any other branch and its own outage is checked, as in PyPSA's `optimize_security_constrained`; `transformer_contingencies` does not affect it. The numbers `l` and `k` count the lines in the order of the configuration, without those whose two ends are the same bus, and then the transformers. Constraint names `scopf_line{l}_outage{k}_t{t}_pos` / `_neg`. The solve adds the ones it needs (see [Limits on demand](#limits-on-demand)).

**Generation** (if `generation_enabled`):

- With `corrective_enabled: false`: the preventive headroom test N1-1 (`scopf_n1_gen_reserve_t{t}`, shortfall `scopf_n1_gen_reserve_shortfall_t{t}`).
- With `corrective_enabled: true`: re-dispatch after the trip. Every non-renewable unit other than \((g^*, n^*)\), reservable or not, contributes its headroom up to what it can ramp in one step, and batteries their headroom:

\[
\sum_{(g,n) \neq (g^*,n^*)} r_{g,n,t} + \sum_{b,n} \left( \bar{P}^{dis}_{b,n} - p^{dis}_{b,n,t} + p^{ch}_{b,n,t} \right) + s^{gen}_t \geq p_{g^*,n^*,t}, \qquad 0 \leq r_{g,n,t} \leq \min\left( h_{g,n,t},\; \bar{P}_{g,n} \, R^{up}_{g,n} \Delta t \right)
\tag{SCOPF-2}
\]

with \(h_{g,n,t}\) the unit's headroom as in N1-1 and no ramp cap when `ramp_up` is 0 or \(R^{up} \Delta t \geq 1\) (`n1_corrective_gen_t{t}`, shortfall `n1_corrective_gen_shortfall_t{t}`). `corrective_enabled` has no effect without `scopf_enabled`.

All slacks are priced at `penalties.loss_of_reserve_static` and reported as `n1_security_shortfall_cost`.

#### Limits on demand

A network of \(L\) branches has up to \(2L(L-1)\) SCOPF-1 constraints per step, and few of them bind. The model is built without them. `optimize_contingencies!()` solves it, computes \(f_l + \text{LODF}_{l,k} f_k\) for every pair and step from the solution, adds each constraint the solution violates (by more than \(10^{-4}\) MW plus \(10^{-6}\) of the capacity) with the overload \(o_{l,t}\) it needs, and solves again until none is violated. This is the method of PowerModelsSecurityConstrained (`run_c1_scopf_ptdf_cuts!`).

The result is the optimum of the model with every constraint: the ones left out hold at the solution, with \(o_{l,t} = 0\) where branch \(l\) has none at step \(t\), and their duals are 0. A model without them is also a relaxation, so if it is infeasible the full one is too.

- With line losses, each solve of the loss repair adds the constraints its own solution violates, so the repair takes the steps it would take with all of them.
- In unit commitment each round solves the MIP to the solver's `gap`. The prices come from the LP with the commitment fixed, which checks the outages of its own solution.
- `trans_reserve_duals` and `binding_contingencies` cover the constraints with a dual other than 0.
- Only the constraints in use appear in the model by name, and a model file written before the solve has none. The solver log shows one solve per round, and `solver.time_limit` applies to each.

In a 48 h unit commitment window of a Cuba case (266 lines) the model has 127,572 rows at the end, 41 of them outage constraints, instead of 3,382,411, with the same objective.

### Post-Optimization Contingency Analysis

The following analyses run in Python after the dispatch (`contingency.py`, `n1_assessment.py`) and do not change the optimization.

#### Contingency Screening

The Performance Index (PI) provides a fast screening metric:

\[
\text{PI}_c = \sum_l \left(\frac{f_{l}^{(c)}}{\bar{F}_l}\right)^2
\tag{PI}
\]

Contingencies with PI below a threshold are unlikely to cause overloads and can be skipped (`pi_screening_threshold`, default 0 = analyze all). The `screen_contingencies()` method returns a ranked list of the most critical contingencies.

#### Transformer Contingencies

Transformers are modeled as branches with their own impedance and thermal rating. When a transformer trips, the B-matrix is rebuilt without that branch, identical to a line outage (`transformer_contingencies`).

#### Battery Contingencies

Batteries actively discharging act as generation sources. When a discharging battery trips, the power deficit is redistributed among remaining generators using the same droop-based or pro-rata redistribution as generator contingencies. Only batteries with net injection > 0 are considered (`battery_contingencies`).

#### N-1-1 (N-k) Analysis

Sequential contingency analysis (`contingency_depth: n1_1`): after the first element trips and power redistributes, a second contingency is evaluated on the stressed system. The `analyze_n1_1()` method:

1. Applies the first contingency → post-contingency state
2. Rebuilds a modified snapshot reflecting the new operating point
3. Applies the second contingency on the modified state

The `screen_n1_1()` method identifies the most critical pairs by first finding N-1 contingencies that stress lines above a threshold (default 80% loading), then testing those stressed lines as second contingencies.

#### Droop-Based Generation Redistribution

With `redistribution_mode: droop`, remaining generators pick up a lost unit's output with droop-based participation factors instead of pro-rata:

\[
\Delta P_g = \frac{(1/R_g) \cdot P^{rated}_g}{\sum_{g'} (1/R_{g'}) \cdot P^{rated}_{g'}} \cdot P^{lost}
\]

where \(R_g\) is the generator's droop coefficient. This matches the primary frequency response assumption from the frequency analysis module.

#### Integrated N-1 Assessment

The `IntegratedN1Analyzer` combines three security dimensions into a unified assessment:

| Dimension | Metric | Source |
|-----------|--------|--------|
| Thermal | Line overloads, load shedding | `ContingencyAnalyzer` / `ACContingencyAnalyzer` |
| Frequency | ROCOF, nadir | `FrequencyAnalyzer` |
| Voltage | Bus voltage violations | `NativeACBridge` / `PandapowerBridge` |

Each contingency receives a composite severity score:

\[
S = \underbrace{\max\_\text{overload}\%}_{\text{thermal}} + \underbrace{\frac{P^{shed}}{P^{demand}} \times 100}_{\text{load shed}} + \underbrace{(\Delta f^{lim} - f^{nadir}) \times 20}_{\text{frequency}} + \underbrace{\sum |V^{viol}| \times 100}_{\text{voltage}}
\]

### N-1 Results in HDF5

When N-1 security is active, the following data is exported to the HDF5 output file under each year's `n1_security/` group:

| Dataset | Shape | Description |
|---------|-------|-------------|
| `gen_reserve_duals` | `[hours]` | Dual of generation N-1 reserve constraint (USD/MW) |
| `trans_reserve_duals/` | Group | Duals of SCOPF transmission constraints per branch/outage pair |
| `binding_contingencies` | String array | Names of binding contingency constraints |
| `security_cost` | Scalar attr | Cost of N-1 security ($): objective with N-1 minus objective without it, with `compute_security_cost: true`; 0 otherwise |

### Configuration

`n1_security` is a top-level section of the configuration:

```yaml
n1_security:
  enabled: true
  apply_to_modes: [development, unit_commitment]
  transmission_enabled: true
  transmission_reserve_factor: 0.70
  generation_enabled: true
  scopf_enabled: false            # true: LODF post-contingency limits instead of preventive N-1
  corrective_enabled: false       # SCOPF generation N-1 by ramp-limited re-dispatch
  compute_security_cost: false    # true: re-solve each window without N-1 for n1_security_cost
```

### Cost of N-1 security

With `compute_security_cost: true`, every operational window that has N-1 constraints is solved a second time without them (`compute_n1_security_cost!`, `power_system.jl`): the solved model is copied, including the primary-energy block and user constraints, and the copy is re-solved with the N-1 shortfall and overload slacks free of charge, which makes all N-1 constraints inactive (they are soft). The difference

\[
C^{\text{N-1}} = z^{\text{with N-1}} - z^{\text{without N-1}}
\]

is the window's `n1_security_cost`: the re-dispatch, commitment and shortfall cost that security adds. In a rolling horizon both objectives are valued over the window's committed steps only, as the window's objective is (each cost term for the hours it belongs to, the overlap tail left to the next window), and the year's value adds those differences. In unit commitment both solves stop at the solver's `gap`, so the difference is exact only up to that gap. The extra solve roughly doubles the solve time; with the option off, `n1_security_cost` is 0.

### Computational Impact

Preventive N-1 adds two constraints and one slack per critical line and hour, plus one constraint per hour for generation. SCOPF adds the line-outage constraints its solutions violate, and solves the window once more per round. To keep the model small, apply N-1 only to the modes where it is needed (`apply_to_modes`), use the network reduction (`network_reduction`, see [Config Reference](../reference/config-reference.md#networkreductionconfig)) for large networks, and use the post-optimization analysis to study contingencies in detail.

Implemented in `add_n1_security_constraints!()` and `add_scopf_constraints!()` in `power_system.jl`, and in `contingency_limits.jl`.

---


## Example: 3-Bus System

A small lossless example (`loss_model: none`) illustrates the DC power flow formulation, with \(S_{base} = 100\):

```
    Bus 1 (Slack, Gen=130MW)
     / \
  L1/   \L2
   /     \
Bus 2     Bus 3
(D=100MW) (D=80MW, Gen=50MW)
    \     /
   L3\   /
      \ /
```

**Network data:**

| Line | From | To | Reactance (pu) | Susceptance \(S_{base}/x\) (MW/rad) | Capacity (MW) |
|------|------|----|-----------------|------|---------------|
| L1 | 1 | 2 | 0.10 | 1000 | 150 |
| L2 | 1 | 3 | 0.15 | 666.7 | 100 |
| L3 | 2 | 3 | 0.20 | 500 | 80 |

**Incidence matrix K:**

|  | L1 | L2 | L3 |
|--|----|----|-----|
| Bus 1 | +1 | +1 | 0 |
| Bus 2 | -1 | 0 | +1 |
| Bus 3 | 0 | -1 | -1 |

**Kirchhoff's voltage law (DC-2):** the network has one cycle, 1 → 2 → 3 → 1, which runs L1 and L3 forwards and L2 backwards. With \(K x_l / S_{base}\) = 100, 150 and 200:

- \(100\,f_1 + 200\,f_3 - 150\,f_2 = 0\)

**KCL at each bus (DC-1):**

- Bus 1: 130 = f₁ + f₂
- Bus 2: −100 = −f₁ + f₃
- Bus 3: 50 − 80 = −f₂ − f₃

**Solution:** f₁ ≈ 87.8 MW, f₂ ≈ 42.2 MW, f₃ ≈ −12.2 MW (L3 flows from bus 3 to bus 2). All flows are within capacity. The angles follow from the flows (DC-4), with θ₁ = 0: θ₂ = −87.8 / 1000 = −0.0878 rad and θ₃ = −42.2 / 666.7 = −0.0633 rad.


---


## AC Power Flow Verification

The DC power flow approximation is computationally efficient and well-suited for optimization, but it neglects voltage magnitude variations and reactive power. ESFEX provides an optional post-DC AC power flow verification step that runs a full Newton-Raphson solver on the DC-OPF dispatch solution, validating that the operating point is physically feasible under the full AC power flow equations.

### Purpose

It runs in unit-commitment dispatch, for systems with more than one bus, when `power_flow_mode: dcopf_ac_verify` or `ac_power_flow.enabled: true`.

The AC verification serves as a validation layer, not a re-optimization:

1. **Voltage profile validation** — Verify that bus voltage magnitudes remain within acceptable bounds (typically 0.90–1.10 p.u.) under the dispatch solution determined by the DC-OPF.
2. **Reactive power assessment** — Compute reactive power flows and generator reactive power output, which are invisible to the DC approximation.
3. **Accurate loss computation** — Calculate true \(I^2R\) + \(I^2X\) losses on each branch, including both active and reactive components.
4. **Thermal limit verification** — Check each branch's apparent power, \(\max(\sqrt{P_{from}^2+Q_{from}^2}, \sqrt{P_{to}^2+Q_{to}^2})\) in MVA, against its rating: `rated_power_mva` for a transformer and `capacity_mw` for a line, its MW taken as MVA as in the [AC-OPF](ac-power-flow.md). A rating of 0 is no limit. DC lines and converters are not checked: they carry the flow the dispatch set within their rating, and exchange no reactive power.
5. **Violation detection** — Flag voltage violations and line overloads that the DC approximation may miss, providing feedback for the planner.

### Dual Implementation

ESFEX offers two AC power flow implementations:

| Implementation | File | Engine | Use Case |
|---------------|------|--------|----------|
| Native Julia NR | `transmission_ac.jl` | Custom Newton-Raphson (polar form) | Integrated post-dispatch verification |
| Pandapower bridge | `pandapower_bridge.py` | pandapower Newton-Raphson | GUI analysis, IEC 60909 short-circuit |

#### Julia Newton-Raphson (`transmission_ac.jl`)

The native solver implements the standard Newton-Raphson method in polar coordinates:

- **Y-bus construction** from line impedances (π-model) and transformer models (with tap ratio)
- **Scheduled injections**: each bus's net active power is what leaves it over its branches in the DC solution, plus its half of their losses under the DC loss model. It is the right-hand side of the bus's balance in the dispatch, so every term of that balance is in it: generation, storage, the load served (demand less load shedding), electric vehicles, converters, electrolyzers and pumping. Reactive demand is the load served at each bus at a power factor of 0.9 lagging
- **Bus classification**: Slack (reference, known \(|V|\) and \(\theta\)), PV (generators, known \(P\) and \(|V|\)), PQ (loads, known \(P\) and \(Q\))
- **Islands**: every island of the network has its own reference, as in the dispatch. The island of the system's slack bus uses it; any other island uses its bus with the most dispatchable capacity (the units that are not variable renewables), the rule PyPSA applies to a sub-network, or its first bus when it has none
- **Jacobian**: 4-submatrix structure \(\mathbf{J} = [H, N; M, L]\) where \(H = \partial P/\partial\theta\), \(N = \partial P/\partial|V|\), \(M = \partial Q/\partial\theta\), \(L = \partial Q/\partial|V|\)
- **Convergence**: \(\max(|\Delta P|, |\Delta Q|) < \epsilon\) (default \(\epsilon = 10^{-6}\))
- **Initialization**: DC voltage angles as warm-start for \(\theta\), flat start (1.0 p.u.) for \(|V|\)

The solver takes the DC-OPF dispatch result and network data as input, and returns per-bus voltages, per-branch active/reactive power flows, total losses, voltage violations, and line overloads.

The verification runs on the steps `check_hours` selects among those each window commits (its look-ahead is dispatched again by the next window). Its results go to the group [`ac_power_flow/`](../reference/hdf5-output-schema.md#ac_power_flow) of the results file, on the year's time axis, and its figures to `esfex summary`. The run logs one line per year, as a warning when a power flow did not converge or a limit is exceeded.

#### Native AC Power Flow Bridge (`native_ac_bridge.py`)

The native AC bridge uses the Julia Newton-Raphson solver (`transmission_ac.jl`) directly from the GUI, without requiring external dependencies. It converts the Studio state (`GuiSystemState`) into flat arrays, passes them to Julia via `solve_gui_ac_power_flow()`, and returns results in the same `ACPowerFlowResult` format used throughout the analysis pipeline.

The bridge implements the same duck-typed interface as the pandapower bridge, making it a drop-in replacement for AC power flow and N-1 contingency analysis. The GUI prefers the native bridge when available and falls back to pandapower automatically.

#### Pandapower Bridge (`pandapower_bridge.py`)

The pandapower bridge is now used exclusively for IEC 60909 short-circuit analysis (`ikss`, `ip`, `sk`) via `pandapower.shortcircuit.calc_sc()`. AC power flow has been migrated to the native Julia solver, reducing the external dependency footprint.

### AC Contingency Analysis

The `ACContingencyAnalyzer` extends N-1 security analysis to the AC domain:

- For each contingency (generator or line loss), the element is taken out of service in the bridge network
- For generator loss: output is redistributed pro-rata to remaining dispatchable generators based on headroom
- AC power flow is re-solved; if it diverges, the analysis falls back to DC contingency results
- Post-contingency results include voltage magnitudes, reactive power, line loading percentages, and voltage violation detection
- The analyzer is backend-agnostic: it works with both `NativeACBridge` (default) and `PandapowerBridge` through duck typing

### Configuration

Settings are read from the system's `ac_power_flow` section:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `max_iterations` | 50 | Maximum Newton-Raphson iterations |
| `tolerance` | 1e-6 | Convergence tolerance on power mismatch |
| `base_mva` | 100.0 | System base power for per-unit conversion |
| `voltage_min_pu` | 0.90 | Lower voltage magnitude limit |
| `voltage_max_pu` | 1.10 | Upper voltage magnitude limit |
| `check_hours` | `peak` | Steps checked in each dispatch window: `all`, `peak` (the one with the most generation) or `sample` (`sample_count` at a regular interval from the first) |
| `sample_count` | 24 | Steps per window with `check_hours: sample` |

### References

The DC power flow approximation is formally analyzed by Stott et al. [**[1]**](../reference/bibliography.md#ref1). The general power systems analysis framework follows Glover et al. [**[41]**](../reference/bibliography.md#ref41). PTDF and LODF factors for fast contingency screening follow Van Hertem et al. [**[42]**](../reference/bibliography.md#ref42) and Guler et al. [**[43]**](../reference/bibliography.md#ref43). Security-constrained OPF with post-contingency corrective actions follows Capitanescu et al. [**[34]**](../reference/bibliography.md#ref34) and Monticelli et al. [**[44]**](../reference/bibliography.md#ref44). Performance index-based contingency screening follows Ejebe and Wollenberg [**[45]**](../reference/bibliography.md#ref45). AC power flow verification uses Newton-Raphson as implemented in MATPOWER [**[46]**](../reference/bibliography.md#ref46) and pandapower [**[47]**](../reference/bibliography.md#ref47).

See the [full bibliography](../reference/bibliography.md) for complete citation details.
