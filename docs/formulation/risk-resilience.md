# Risk & Resilience Analysis

The risk and resilience module provides risk measures (CVaR, min-max regret), climate-adjusted resource modeling under Shared Socioeconomic Pathways, natural hazard fragility functions, and resilience metrics. It enables planners to move beyond expected-cost minimization and quantify the robustness of capacity expansion plans against low-probability, high-consequence events. Notation follows the conventions in the [Formulation Overview](overview.md).

!!! warning "What reaches the optimization"
    Only the per-element `risk_coefficient` (Level 1, [Section 6.1](#61-hazard-aware-capacity-constraints)) enters the optimization, as a factor on the unit's availability in every hour of the master problem and of the dispatch. The CVaR and min-max regret objectives, hazard scenarios, recovery dynamics, insurance cost and sectoral VOLL described below are computed by the Risk & Resilience Workbench (`models/hazard_assessment.py`) as analysis and post-processing; the `risk` configuration section is not read by the master problem or the dispatch.

The module references the following international standards:

- **ISO 31000:2018** — Risk management principles and guidelines, including the risk assessment process (identification → analysis → evaluation → treatment) and the ALARP (As Low As Reasonably Practicable) framework for risk classification (§6.5).
- **ISO/IEC 31010:2019** — Risk assessment techniques, including Monte Carlo simulation (B.11), sensitivity analysis (B.10), and copula-based dependence modeling (B.16).
- **ISO 22372:2025** — Referenced for its qualitative resilience framework (four adaptive capacities). ESFEX does not score those capacities; its quantitative metrics are LOLE, LOLP and EENS by capacity-state enumeration (Billinton & Allan) and the drop \(\Lambda\) and duration \(E\) of each scenario (Panteli et al.), Section 7.

---


## 1. Overview


The module operates in three complementary modes:

1. **Pre-optimization (risk-aware investment).** Hazard maps and fragility functions give a per-element risk coefficient that derates the unit's availability in the master problem and in the dispatch (implemented). Turning hazard maps into discrete damage scenarios that enter the stochastic master problem as recourse blocks, with a risk measure in the objective, is **not implemented**.

2. **During-optimization (stochastic with CVaR).** Extending the two-stage stochastic program from [Stochastic Programming](stochastic-programming.md) with CVaR variables and constraints is **not implemented**; the stochastic master minimizes expected cost. The formulation in Section 2 is kept as the design reference.

3. **Post-optimization (robustness evaluation).** The Workbench estimates the system's LOLE, LOLP and EENS under the hazard scenarios by state enumeration against the hourly demand of one year, and for each scenario the drop of available capacity and how long it lasts ([Section 7](#7-resilience-metrics)), alongside sensitivity analysis. It does not re-dispatch the optimization model.

An interactive **Risk & Resilience Workbench** (GUI) provides a 3-step wizard: (1) Risk Analysis — fetches the hazard data of seven hazards from public services, runs composite risk assessment with fragility functions, computes per-element risk coefficients, and displays failure probability heatmaps, EAL, IM exceedance curves, and sensitivity analysis; (2) Scenarios — climate projections (SSP pathways with demand adjustment) and hazard disaster scenarios for stochastic optimization; (3) Results & Export — summary, CSV/JSON/YAML export, and ISO 31000 §6.7 structured HTML reporting. All charts are exportable as PNG/SVG/PDF.

The foundation of all three modes is the scenario-based stochastic programming framework described in [Stochastic Programming](stochastic-programming.md). The present document defines the additional mathematical structures layered on top of that foundation.

---


## 2. Risk Measures


### 2.1 Expected Cost (Risk-Neutral)


The baseline stochastic objective minimizes expected cost across all scenarios, as defined in STOCH-OBJ of [Stochastic Programming](stochastic-programming.md):

\[
\min \; Z^{stoch} = C^{1st}(I) + \sum_{s=1}^{S} \pi_s \, C^{op}_s
\tag{RISK-0}
\]

| Symbol | Description |
|--------|-------------|
| \(C^{1st}(I)\) | First-stage investment cost (scenario-independent) |
| \(\pi_s\) | Probability of scenario \(s\) |
| \(C^{op}_s\) | Second-stage operational cost under scenario \(s\) |

This formulation is risk-neutral: it treats a scenario with moderate cost and a scenario with catastrophic cost symmetrically, weighted only by probability. For long-lived infrastructure exposed to tail risks, a risk-neutral objective may lead to underinvestment in resilience.

### 2.2 Conditional Value-at-Risk (CVaR)


The Conditional Value-at-Risk at confidence level \(\alpha\) is the expected loss in the worst \((1-\alpha)\) fraction of scenarios. Following Rockafellar and Uryasev [**[71]**](../reference/bibliography.md#ref71), CVaR admits a convex reformulation that can be embedded directly in a linear program.

**Definition.** Let \(L_s\) denote the total cost (loss) under scenario \(s\). The CVaR at confidence level \(\alpha \in (0,1)\) is:

\[
\mathrm{CVaR}_\alpha(L) = \min_{\eta} \left\{ \eta + \frac{1}{1 - \alpha} \sum_{s=1}^{S} \pi_s \, z_s \right\}
\tag{RISK-1}
\]

subject to the auxiliary constraints:

\[
z_s \geq L_s - \eta, \quad z_s \geq 0, \qquad \forall s \in \mathcal{S}
\tag{RISK-2}
\]

| Symbol | Domain | Description |
|--------|--------|-------------|
| \(\eta\) | \(\mathbb{R}\) | Value-at-Risk (VaR) threshold variable |
| \(z_s\) | \(\mathbb{R}_+\) | Excess loss above VaR in scenario \(s\) |
| \(\alpha\) | \((0,1)\) | Confidence level (e.g., 0.95 means worst 5%) |
| \(L_s\) | \(\mathbb{R}\) | Total system cost under scenario \(s\) |

At the optimum, \(\eta^*\) equals the Value-at-Risk \(\mathrm{VaR}_\alpha\), and \(z_s^* = \max(L_s - \eta^*, 0)\) captures the excess loss above VaR. The CVaR is then the conditional expectation of losses exceeding VaR.

**Risk-averse objective.** The risk-neutral expected cost is combined with CVaR through a convex combination controlled by the risk-aversion parameter \(\lambda\):

\[
\min \; Z^{risk} = (1 - \lambda) \sum_{s=1}^{S} \pi_s \, L_s \;+\; \lambda \left[ \eta + \frac{1}{1 - \alpha} \sum_{s=1}^{S} \pi_s \, z_s \right]
\tag{RISK-3}
\]

| Symbol | Range | Description |
|--------|-------|-------------|
| \(\lambda\) | \([0, 1]\) | Risk-aversion weight: 0 = risk-neutral, 1 = pure CVaR minimization |
| \(\alpha\) | \((0, 1)\) | CVaR confidence level; typical values: 0.90, 0.95, 0.99 |

When \(\lambda = 0\), the formulation reduces to expected-cost minimization (RISK-0). When \(\lambda = 1\), the optimizer minimizes only the tail risk, ignoring average performance. Intermediate values produce a Pareto trade-off between expected cost and tail-risk protection.

The formulation remains a linear program: \(\eta\) is a free variable, \(z_s\) are non-negative continuous variables, and the constraints (RISK-2) are linear. The number of additional variables is \(1 + S\) and the number of additional constraints is \(S\).

**Implementation status.** The LP form (RISK-2, RISK-3) is not part of any ESFEX optimization model. `risk.risk_measure`, `risk.cvar_alpha` and `risk.cvar_lambda` are used only by the post-optimization backend below.

**Post-optimization CVaR backend.** The Risk Workbench also computes CVaR for post-optimization risk assessment via Monte Carlo perturbation of hazard intensities. The `CompositeRiskAssessment` class generates \(N\) perturbed hazard maps (each IM multiplied by \(1 + \epsilon\), \(\epsilon \sim \mathcal{N}(0, \sigma^2)\)), computes the deterministic EAL for each sample, sorts the resulting distribution, and returns the risk-adjusted EAL:

\[
EAL_{risk} = (1 - \lambda) \cdot \mathbb{E}[EAL] + \lambda \cdot \mathrm{CVaR}_\alpha(EAL)
\tag{RISK-3b}
\]

where \(\mathrm{CVaR}_\alpha(EAL) = \mathbb{E}[EAL \mid EAL \geq \mathrm{VaR}_\alpha(EAL)]\) is the mean of the worst \((1-\alpha)\) fraction of the simulated EAL distribution.

### 2.3 Min-Max Regret


An alternative to CVaR for decision-makers who wish to minimize worst-case disappointment relative to hindsight-optimal decisions [**[75]**](../reference/bibliography.md#ref75). Let \(f(x, s)\) be the cost of decision \(x\) under scenario \(s\), and let \(f^*(s)\) be the optimal cost achievable if scenario \(s\) were known in advance:

\[
\min_{x \in \mathcal{X}} \; \max_{s \in \mathcal{S}} \left\{ f(x, s) - f^*(s) \right\}
\tag{RISK-4}
\]

| Symbol | Description |
|--------|-------------|
| \(f(x, s)\) | Total cost of investment plan \(x\) under scenario \(s\) |
| \(f^*(s)\) | Hindsight-optimal cost for scenario \(s\) (obtained by solving \(S\) deterministic problems) |
| \(\mathcal{X}\) | Feasible investment set |

Computing \(f^*(s)\) requires solving \(S\) independent deterministic Master Problems, one per scenario. With these values precomputed, the minimax problem is reformulated by introducing an epigraph variable \(\rho\):

\[
\min_{x \in \mathcal{X}, \, \rho} \; \rho \qquad \text{subject to} \quad f(x, s) - f^*(s) \leq \rho, \quad \forall s \in \mathcal{S}
\tag{RISK-5}
\]

| Symbol | Domain | Description |
|--------|--------|-------------|
| \(\rho\) | \(\mathbb{R}_+\) | Maximum regret (epigraph variable) |

This is a single LP (or MIP if the original problem is MIP) with \(S\) additional constraints linking the scenario costs to the epigraph variable.

**Post-optimization minimax regret backend.** For post-optimization analysis, the `CompositeRiskAssessment` class implements minimax regret by generating an ensemble of perturbed hazard maps and computing the worst-case EAL:

\[
EAL_{minimax} = \max_{s \in \{1, \ldots, N\}} EAL_s
\tag{RISK-5b}
\]

where each \(EAL_s\) is the deterministic Expected Annual Loss under a perturbed hazard intensity map \(s\). This provides the most conservative risk estimate — it is always at least as large as the CVaR-adjusted EAL.

### 2.4 Chance-Constrained Formulation


Chance constraints [**[72]**](../reference/bibliography.md#ref72) enforce that critical reliability requirements are met with high probability rather than in every scenario:

\[
\mathbb{P}\!\left( g(x, \xi) \leq 0 \right) \geq 1 - \varepsilon
\tag{RISK-6}
\]

| Symbol | Description |
|--------|-------------|
| \(g(x, \xi)\) | Constraint violation function (e.g., load shedding exceeds threshold) |
| \(\xi\) | Random vector representing uncertain parameters |
| \(\varepsilon\) | Allowed violation probability (e.g., 0.05 for 95% reliability) |

**Sample Average Approximation (SAA).** With a finite set of \(S\) scenarios, the chance constraint is approximated as:

\[
\frac{1}{S} \sum_{s=1}^{S} \mathbb{1}\!\left[ g(x, \xi_s) \leq 0 \right] \geq 1 - \varepsilon
\]

This is reformulated using binary indicator variables \(u_s \in \{0, 1\}\):

\[
g(x, \xi_s) \leq M \cdot (1 - u_s), \quad \forall s \in \mathcal{S}
\]

\[
\sum_{s=1}^{S} u_s \geq \lceil (1 - \varepsilon) \cdot S \rceil
\]

where \(M\) is a sufficiently large constant. The binary variables make this a MIP, increasing computational cost relative to the CVaR formulation.

---


## 3. Climate-Adjusted Resource Modeling


### 3.1 Shared Socioeconomic Pathways (SSPs)


Climate scenarios follow the IPCC AR6 framework of Shared Socioeconomic Pathways combined with Representative Concentration Pathways. Each SSP defines a trajectory for greenhouse gas concentrations and the resulting climate response.

| SSP Scenario | Radiative Forcing | Description | Approx. Warming by 2100 |
|-------------|-------------------|-------------|--------------------------|
| SSP1-2.6 | 2.6 W/m\(^2\) | Sustainability -- low challenges to mitigation and adaptation | +1.8 C |
| SSP2-4.5 | 4.5 W/m\(^2\) | Middle of the road -- moderate challenges | +2.7 C |
| SSP3-7.0 | 7.0 W/m\(^2\) | Regional rivalry -- high challenges to mitigation | +3.6 C |
| SSP5-8.5 | 8.5 W/m\(^2\) | Fossil-fueled development -- very high emissions | +4.4 C |

Each SSP translates into modified availability profiles for renewable generators, adjusted demand curves, and altered extreme-event frequencies. The Workbench builds SSP scenarios with probability weights \(\pi_s\) (`risk.climate_scenarios`); they are not passed to the stochastic master, whose scenarios come from `stochastic_scenarios`.

### 3.2 Climate-Adjusted Availability Profiles


The pipeline for generating climate-adjusted capacity factors proceeds in three steps: (1) obtain downscaled climate projections from the NASA NEX-GDDP-CMIP6 dataset, (2) apply bias correction relative to historical observations, and (3) convert corrected meteorological variables to technology-specific capacity factors.

**Bias correction via quantile mapping.** Let \(F_{model}\) and \(F_{obs}\) denote the cumulative distribution functions of the climate model output and the historical observations, respectively. The corrected value is:

\[
x^{corrected} = F_{obs}^{-1}\!\left( F_{model}(x^{raw}) \right)
\tag{RISK-7}
\]

| Symbol | Description |
|--------|-------------|
| \(x^{raw}\) | Raw climate model output (e.g., GHI, wind speed, temperature) |
| \(F_{model}\) | CDF of the climate model for the historical reference period |
| \(F_{obs}\) | CDF of the observed historical data |
| \(F_{obs}^{-1}\) | Inverse CDF (quantile function) of the observations |

This ensures that the statistical distribution of the corrected projections matches the observed distribution while preserving the climate change signal (trend).

**Solar PV capacity factor.** The capacity factor under climate scenario \(s\) at time step \(t\) accounts for module temperature derating:

\[
CF^{solar}_s(t) = \eta_{module} \cdot \left(1 - \gamma_{temp} \cdot \left(T^{cell}_{s}(t) - 25\right)\right) \cdot \frac{GHI_s(t)}{GHI_{STC}}
\tag{RISK-8}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(\eta_{module}\) | -- | Module efficiency at Standard Test Conditions (STC) |
| \(\gamma_{temp}\) | 1/C | Temperature coefficient of power (typically 0.003--0.005 for c-Si) |
| \(T^{cell}_s(t)\) | C | Cell temperature under scenario \(s\) |
| \(GHI_s(t)\) | W/m\(^2\) | Global horizontal irradiance under scenario \(s\) |
| \(GHI_{STC}\) | W/m\(^2\) | Reference irradiance at STC (1000 W/m\(^2\)) |

Cell temperature is estimated from ambient temperature \(T_{amb}\) and irradiance using the NOCT model: \(T^{cell} = T_{amb} + (NOCT - 20) \cdot GHI / 800\).

**Wind capacity factor.** Wind power output is computed from the turbine power curve with air density correction:

\[
CF^{wind}_s(t) = P_{curve}\!\left(v_s(t)\right) \cdot \frac{\rho_s}{\rho_0}
\tag{RISK-9}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(P_{curve}(v)\) | -- | Normalized turbine power curve as a function of wind speed |
| \(v_s(t)\) | m/s | Hub-height wind speed under scenario \(s\) |
| \(\rho_s\) | kg/m\(^3\) | Air density under scenario \(s\) (temperature- and pressure-dependent) |
| \(\rho_0\) | kg/m\(^3\) | Reference air density (1.225 kg/m\(^3\) at sea level, 15 C) |

Air density decreases with rising temperature, reducing wind power output at a given wind speed by approximately 0.3--0.5% per degree Celsius of warming.

### 3.3 Temperature-Dependent Demand


Climate change affects electricity demand through heating and cooling loads. The demand under climate scenario \(s\) is modeled using heating degree days (HDD) and cooling degree days (CDD):

\[
D_s(t) = D_{base}(t) + \alpha_{heat} \cdot HDD_s(t) + \alpha_{cool} \cdot CDD_s(t)
\tag{RISK-10}
\]

\[
HDD_s(t) = \max\!\left(T_{base} - T_s(t),\; 0\right)
\tag{RISK-11a}
\]

\[
CDD_s(t) = \max\!\left(T_s(t) - T_{base},\; 0\right)
\tag{RISK-11b}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(D_{base}(t)\) | MW | Base demand profile (weather-normalized) |
| \(\alpha_{heat}\) | MW/degree-day | Heating demand sensitivity coefficient |
| \(\alpha_{cool}\) | MW/degree-day | Cooling demand sensitivity coefficient |
| \(T_s(t)\) | C | Ambient temperature under scenario \(s\) |
| \(T_{base}\) | C | Base temperature for HDD/CDD calculation (typically 18 C) |
| \(HDD_s(t)\) | degree-days | Heating degree days |
| \(CDD_s(t)\) | degree-days | Cooling degree days |

In tropical climates, \(\alpha_{heat} \approx 0\) and cooling dominates. The demand scaling factors in the YAML configuration (`demand_scale` per SSP) provide a simplified alternative when detailed temperature projections are unavailable.

### 3.4 Compound Climate Events


Compound events are defined as the simultaneous or sequential occurrence of multiple climate extremes whose combined impact exceeds the sum of individual effects. Examples include:

- **Heat wave + drought**: Increased cooling demand, reduced hydro inflows, reduced thermal plant cooling capacity.
- **Low wind + high demand**: Extended periods of low wind coinciding with winter demand peaks ("Dunkelflaute").
- **Storm surge + heavy rainfall**: Coastal flooding exacerbated by compound inundation.

Joint probability is modeled via copulas. Let \(U = F_1(X_1)\) and \(V = F_2(X_2)\) be the marginal CDFs of two hazard intensities. The joint CDF is:

\[
F(X_1, X_2) = C\!\left(F_1(X_1),\, F_2(X_2);\; \theta\right)
\]

where \(C(u, v; \theta)\) is a copula function parameterized by \(\theta\). Common choices include the Gaussian copula (for symmetric dependence) and the Clayton copula (for lower tail dependence, appropriate when extremes tend to co-occur). Compound event scenarios are generated by sampling from the joint distribution and included in the stochastic scenario set with appropriate probability weights.

---


## 4. Natural Hazard Risk Assessment


### 4.1 Hazard Characterization


Each natural hazard is characterized by an intensity measure (IM) that quantifies the severity of an event at a specific location.

| Hazard (id) | Intensity Measure (IM) | Units | Source (Section 11.1) |
|--------|----------------------|-------|----------------|
| Earthquake (`earthquake`) | Peak ground acceleration (PGA) on rock | g | GEM Global Seismic Hazard Map v2023.1 [**[100]**](../reference/bibliography.md#ref100), or the user's rasters |
| Tropical cyclone (`cyclone`) | 3-second gust wind speed at 10 m | m/s | STORM [**[101]**](../reference/bibliography.md#ref101), 10-minute mean × 1.38 [**[102]**](../reference/bibliography.md#ref102) |
| Riverine flood (`flood`) | Inundation depth | m | WRI Aqueduct Floods v2 [**[103]**](../reference/bibliography.md#ref103) |
| Coastal flooding with sea level rise (`sea_level_rise`) | Inundation depth | m | WRI Aqueduct Floods v2 [**[103]**](../reference/bibliography.md#ref103) |
| Tsunami (`tsunami`) | Run-up height | m | Global Tsunami Model [**[104]**](../reference/bibliography.md#ref104) |
| Wildfire (`wildfire`) | Annual burn probability | 1/year | GFED5.1 burned area [**[94]**](../reference/bibliography.md#ref94), [**[95]**](../reference/bibliography.md#ref95) |
| Volcanic ashfall (`volcanic`) | Tephra thickness | mm | The user's rasters only |

Hazard maps provide the spatial distribution of IM at specified return periods; the Workbench asks for 10, 25, 50, 100, 250, 500 and 1000 years, and each map holds the periods its source gives or derives (Section 11.1). Hazard intensities are evaluated at the **geographic coordinates of each individual element** (generator, battery, transmission endpoint), not at the node centroid. This ensures that equipment spread across a large node area receives location-specific hazard intensities. Elements without explicit coordinates fall back to their parent node's centroid.

### 4.2 Fragility Functions


Fragility functions relate the probability of reaching or exceeding a given damage state to the hazard intensity. Following common practice in structural and infrastructure engineering [**[77]**](../reference/bibliography.md#ref77), [**[78]**](../reference/bibliography.md#ref78), the lognormal CDF is used:

\[
P\!\left(DS \geq ds_i \mid IM = im\right) = \Phi\!\left(\frac{\ln(im) - \ln(\theta_i)}{\beta_i}\right)
\tag{RISK-12}
\]

| Symbol | Description |
|--------|-------------|
| \(\Phi(\cdot)\) | Standard normal cumulative distribution function |
| \(ds_i\) | Damage state \(i\) (Slight, Moderate, Extensive, Complete) |
| \(\theta_i\) | Median capacity (IM value at 50% exceedance probability) for damage state \(i\) |
| \(\beta_i\) | Logarithmic standard deviation (aleatory dispersion) for damage state \(i\) |
| \(\beta_{u,i}\) | Epistemic uncertainty (knowledge-based dispersion); total \(\beta_{total} = \sqrt{\beta_i^2 + \beta_{u,i}^2}\) |
| \(im\) | Observed or simulated hazard intensity |

**Epistemic uncertainty.** All built-in fragility curves include an epistemic uncertainty parameter \(\beta_u\) representing knowledge-based uncertainty in the fragility model parameters. Default values follow FEMA P-58 (2018) Table 3-1: \(\beta_u \approx 0.25\) for empirically derived curves (NHESS-2024, Suppasri-2013) and \(\beta_u \approx 0.30\) for analytically derived curves (PNNL-33587, Wilson-2012/2017). Proxy-derived and expert-judgment curves carry higher \(\beta_u\) (0.3–0.7). The total dispersion used in Monte Carlo uncertainty propagation is \(\beta_{total} = \sqrt{\beta^2 + \beta_u^2}\).

**Damage states.** Four damage states are defined with associated repair cost fractions:

| Damage State | Abbreviation | Typical Repair Cost (% of replacement) | Functional Capacity (%) |
|-------------|--------------|----------------------------------------|------------------------|
| Slight | DS1 | 2--10% | 90--100% |
| Moderate | DS2 | 10--30% | 50--90% |
| Extensive | DS3 | 30--70% | 10--50% |
| Complete | DS4 | 70--100% | 0--10% |

**Representative fragility parameters.** The following table provides representative values compiled from PNNL-33587 [**[78]**](../reference/bibliography.md#ref78) and the NHESS 2024 comprehensive fragility database [**[77]**](../reference/bibliography.md#ref77):

| Infrastructure | Hazard | Damage State | \(\theta_i\) | \(\beta_i\) |
|---------------|--------|-------------|--------------|-------------|
| Solar PV (ground-mounted) | Seismic (PGA) | Extensive | 0.50 g | 0.60 |
| Wind turbine (onshore) | Wind speed | Extensive | 55 m/s | 0.30 |
| Substation (HV) | Flood depth | Moderate | 0.30 m | 0.50 |
| Transmission tower | Wind speed | Extensive | 45 m/s | 0.40 |
| Diesel generator | Seismic (PGA) | Extensive | 0.70 g | 0.50 |
| Battery storage (BESS) | Flood depth | Moderate | 0.20 m | 0.40 |
| Distribution line | Wind speed | Extensive | 40 m/s | 0.35 |

**Wildfire.** A wildfire is not given as a magnitude with return periods. Its intensity is the annual probability that the site burns, taken as the share of the burnable land of its cell that burns per year [**[96]**](../reference/bibliography.md#ref96), and the damage is a share of the element lost when the fire reaches it:

\[
\lambda_n = \frac{1}{Y} \sum_{y=1}^{Y} \frac{A^{burned}_{c(n),y} - A^{crop}_{c(n),y}}{A^{burnable}_{c(n)}},
\qquad
P^{year}_{g}(\text{complete}) = \min\!\left(1, \; \lambda_{n(g)} \, d_g\right)
\tag{RISK-12b}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(\lambda_n\) | 1/year | Annual burn probability at location \(n\), in the 0.25° cell \(c(n)\) |
| \(A^{burned}_{c,y}\), \(A^{crop}_{c,y}\) | m² | Burned area of cell \(c\) in year \(y\), and the part of it that is cropland burning, left out (GFED5.1, 2002-2022) [**[94]**](../reference/bibliography.md#ref94) |
| \(A^{burnable}_{c}\) | m² | Land of the cell that can burn (GFED5) [**[95]**](../reference/bibliography.md#ref95) |
| \(d_g\) | \([0, 1]\) | Share of element \(g\) lost when its site burns: 0.60 for a transmission line, 0.30 for every other type |

- No measured fragility of power assets to fire exists. \(d_g\) is the loss of value of power plants and substations (30 %) and of high-voltage transmission lines (60 %) at the highest flame-length class, over 12 ft, of a wildfire risk assessment made with the method of the US Forest Service [**[97]**](../reference/bibliography.md#ref97). The values are set by expert workshops. A burned area record tells no flame length, so the highest class stands as an upper bound.
- No such assessment gives a value for solar, wind, storage or hydro plants: they take the value of power plants.
- \(\lambda_n\) is the mean of a cell of about 28 km. A site cleared of vegetation burns less often than its cell.
- A cell where nothing burned in the 21 years of the record has \(\lambda_n = 0\), which a longer record could raise. A cell without burnable land has no value.
- Fragility curves loaded by the user for wildfire take the place of \(d_g\); they are evaluated at \(\lambda_n\).

### 4.3 Multi-Hazard Combination


When multiple hazards threaten the same infrastructure, their combined failure probability must account for possible dependencies between hazard occurrences.

**Independent hazards.** If hazard events are statistically independent, the combined probability of damage is:

\[
P_{total} = 1 - \prod_{h=1}^{H} \left(1 - P_h\right)
\tag{RISK-13}
\]

| Symbol | Description |
|--------|-------------|
| \(P_h\) | Probability of damage from hazard \(h\) individually |
| \(H\) | Number of hazard types considered |

**Copula-based dependence.** When hazards exhibit tail dependence (e.g., tropical cyclone wind and storm surge), a copula captures the joint exceedance structure.

*Clayton copula.* Appropriate for lower tail dependence [**[79]**](../reference/bibliography.md#ref79):

\[
C(u_1, \ldots, u_H;\; \theta) = \left(\sum_{i=1}^{H} u_i^{-\theta} - H + 1\right)^{-1/\theta}
\tag{RISK-14}
\]

| Symbol | Description |
|--------|-------------|
| \(u_i\) | Marginal CDF value for hazard \(i\), i.e., \(u_i = F_i(im_i)\) |
| \(\theta > 0\) | Copula dependence parameter (\(\theta \to 0\) gives independence) |

*Gaussian copula.* For symmetric dependence structures (ISO/IEC 31010 B.16), the implementation uses an equi-correlation Gaussian copula. Given individual failure probabilities \(P_1, \ldots, P_H\), the joint failure probability is computed by transforming to the normal space:

\[
z_i = -\Phi^{-1}(P_i), \qquad i = 1, \ldots, H
\tag{RISK-14b}
\]

where the survival quantiles \(z_i\) define a multivariate normal distribution with equi-correlation matrix \(\Sigma\):

\[
\Sigma_{ij} = \begin{cases} 1 & i = j \\ \rho & i \neq j \end{cases}
\tag{RISK-14c}
\]

The combined failure probability is then:

\[
P_{total} = 1 - \Phi_H(\mathbf{z};\; \boldsymbol{0}, \Sigma)
\tag{RISK-14d}
\]

| Symbol | Description |
|--------|-------------|
| \(\Phi^{-1}(\cdot)\) | Inverse standard normal CDF (probit function) |
| \(\rho\) | Equi-correlation coefficient (default: 0.3) |
| \(\Phi_H(\cdot)\) | Multivariate normal CDF of dimension \(H\) |

The Gaussian copula typically yields a lower combined failure probability than the independence assumption when \(\rho > 0\), because positive correlation means hazards are less "additive" — if one has already occurred, others are partially accounted for. This is implemented via `scipy.stats.multivariate_normal.cdf()`.

**MCDA weighted overlay.** For screening-level composite risk assessment (e.g., site selection), a weighted linear combination of normalized risk scores is used:

\[
R_{composite} = \sum_{h=1}^{H} w_h \cdot R_h, \qquad \sum_{h=1}^{H} w_h = 1
\tag{RISK-15}
\]

| Symbol | Description |
|--------|-------------|
| \(R_h\) | Normalized risk score for hazard \(h\), \(R_h \in [0, 1]\) |
| \(w_h\) | Weight reflecting relative importance of hazard \(h\) |

### 4.4 Expected Annual Loss (EAL)


The Expected Annual Loss integrates losses over all possible event intensities, weighted by their annual exceedance frequencies. Using a discrete approximation over return periods:

\[
EAL_{g,h} = \sum_{k=1}^{K} \pi_k \cdot L_{g,h}(im_k),
\qquad
\pi_k = \frac{1}{RP_k} - \frac{1}{RP_{k+1}}
\tag{RISK-16}
\]

The loss of one event is the replacement cost times the damage ratio of each damage state, weighted by the probability of being in that state (Hazus Eq. 11-17 [**[98]**](../reference/bibliography.md#ref98)):

\[
L_{g,h}(im) = V_g \sum_{ds \in \mathcal{D}_{g,h}} P(DS = ds \mid im) \, DR_{ds}(g),
\qquad
P(DS = ds \mid im) = P(DS \geq ds \mid im) - P(DS \geq ds^{+} \mid im)
\tag{RISK-16a}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(RP_k\) | years | Return period for the \(k\)-th intensity level, sorted ascending |
| \(\pi_k\) | 1/year | Annual probability of the events the level stands for; \(1/RP_{K+1} = 0\) |
| \(im_k\) | hazard-specific | Intensity at the element's location for \(RP_k\) |
| \(V_g\) | \$ | Replacement cost of element \(g\) |
| \(\mathcal{D}_{g,h}\) | -- | Damage states the curve set of the component type of \(g\) under hazard \(h\) has (RISK-12) |
| \(ds^{+}\) | -- | The next state of \(\mathcal{D}_{g,h}\) above \(ds\); for the highest state, \(P(DS \geq ds^{+}) = 0\) |
| \(DR_{ds}(g)\) | \([0, 1]\) | Repair cost of state \(ds\) as a share of the replacement cost |
| \(K\) | -- | Number of return-period levels |

The term \(1/RP_k - 1/RP_{k+1}\) is the annual probability of an event with intensity between the \(k\)-th and \((k+1)\)-th levels; the last level stands for every rarer event. Events more frequent than the first return period of the data do not count. A curve set may lack some states (most built-in sets have no *extensive* curve): each state present takes the difference to the next state present. Where two curves cross, the exceedance of a state is raised to the one of the states above it, so no probability is negative. The EAL of a node adds the EAL of its components and hazards.

The damage ratios are the best estimates of Hazus 6.1 Table 11-18 [**[98]**](../reference/bibliography.md#ref98):

| Component types | Hazus class | Slight | Moderate | Extensive | Complete |
|-----------------|-------------|--------|----------|-----------|----------|
| `substation`, `transformer` | Substations | 0.05 | 0.11 | 0.55 | 1.00 |
| `transmission_line` | Electric Default (EDFLT) | 0.05 | 0.15 | 0.60 | 1.00 |
| every other type | Generation Plants | 0.08 | 0.35 | 0.72 | 1.00 |

Hazus has no class for transmission lines; they take its default for electric components. A wildfire's burn probability has no return period and is an event: its loss \(V_g \min(1, \lambda_n d_g)\) (RISK-12b, complete state only; RISK-16a at \(\lambda_n\) when curves loaded by the user take the place of \(d_g\)) is already per year and is added to the sum. An intensity without return period of any other hazard is no event and does not count.

### 4.5 Composite Risk Index


A per-element composite risk index (CRI) aggregates hazard, exposure, and vulnerability at each element's geographic location following the INFORM methodology with geometric aggregation:

\[
CRI_n = \left(\sum_{h=1}^{H} w_h \cdot H_{h,n}\right)^{\alpha_H} \cdot E_n^{\alpha_E} \cdot V_n^{\alpha_V}
\tag{RISK-17}
\]

| Symbol | Range | Description |
|--------|-------|-------------|
| \(H_{h,n}\) | \([0, 10]\) | Hazard score for hazard \(h\) at node \(n\) |
| \(E_n\) | \([0, 10]\) | Exposure score at node \(n\) (installed capacity, population served) |
| \(V_n\) | \([0, 10]\) | Vulnerability score at node \(n\) (equipment age, redundancy) |
| \(\alpha_H, \alpha_E, \alpha_V\) | \((0, 1]\) | Dimension exponents (typically \(1/3\) for equal weighting) |
| \(w_h\) | \([0, 1]\) | Hazard-specific weight within the hazard dimension |

The geometric aggregation ensures that a zero score in any dimension drives the composite index toward zero, reflecting the principle that risk requires the simultaneous presence of hazard, exposure, and vulnerability.

---


## 5. Hazard Scenario Generation


### 5.1 Return-Period Scenarios


The hazard data are intensities per location and return period, so the `ScenarioGenerator` makes one scenario per hazard \(h\) and return period \(RP_k\). The scenario strikes every location with the intensity that location has for that return period. Each element \(g\) is out of service with the probability that it reaches any damage state (RISK-16a) at the intensity of its location \(n(g)\), and stays out, given that it is damaged, for its expected downtime (RISK-17a) over that probability. The recovery of the scenario is the mean of these downtimes weighted by the capacity each element loses:

\[
\pi_{h,k} = \frac{1}{RP_k} - \frac{1}{RP_{k+1}}, \qquad
\phi^{damage}_{g,h,k} = \sum_{ds \in \mathcal{D}_{g,h}} P\!\left(DS = ds \mid im_{h,n(g),k}\right), \qquad
D_{h,k} = \frac{\sum_g C_g \, \mathbb{E}\!\left[T^{down}_{g,h} \mid im_{h,n(g),k}\right]}{\sum_g C_g \, \phi^{damage}_{g,h,k}}
\tag{RISK-17c}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(\pi_{h,k}\) | 1/year | Annual probability of the scenario, the weight of \(RP_k\) in RISK-16 (\(1/RP_{K+1} = 0\)) |
| \(\phi^{damage}_{g,h,k}\) | \([0, 1]\) | Probability that element \(g\) is out of service in the scenario, the share of its capacity lost in expectation |
| \(im_{h,n,k}\) | hazard-specific | Intensity of hazard \(h\) at location \(n\) for the return period \(RP_k\) |
| \(C_g\) | MW | Rated power of element \(g\) |
| \(D_{h,k}\) | h | Recovery of the scenario (`recovery_hours`), at most 8,760 h |

- The scenarios of one hazard exclude each other (one band of return periods each) and add up to \(1/RP_1\), the annual probability of an event at least as strong as the shortest return period of the data. Events more frequent than that do not count.
- The scenarios of different hazards are independent events: their probabilities are annual probabilities, and a list of scenarios does not add up to 1.
- The capacity lost times the recovery, \(D_{h,k} \sum_g C_g \phi^{damage}_{g,h,k} = \sum_g C_g \, \mathbb{E}[T^{down}_{g,h}]\), is the elements' expected MWh out of service. For one element, \(\sum_k \pi_{h,k} \, \phi^{damage}_{g,h,k} \, D_{h,k} / 8760\) is its annual unavailability under that hazard, the quantity behind its risk coefficient (RISK-17b).
- The recovery follows `risk.restoration_days`, the same table as RISK-17b.
- The events of one return period are taken as simultaneous at all locations, which is the upper bound of the damage they do together.
- An element whose probability rounds to zero at four decimals is left out, and so is a scenario that damages nothing.
- The year without any event is listed first, for display, with the probability that none of the hazards has an event:

\[
P_0 = \prod_h \left(1 - \sum_k \pi_{h,k}\right)
\tag{RISK-24}
\]

- Coastal flooding (`sea_level_rise`) has return periods and makes scenarios like river flooding. A hazard held without return period makes no scenario: that is the wildfire, whose burn probability is each site's own, not one event that strikes them all, and enters the risk coefficient only (Section 6.1).
- A scenario typed by hand in the Workbench has a recovery of 1,560 h by default, the 65 days a generation facility takes to recover from complete damage (Hazus 6.1 Table 8-27 [**[98]**](../reference/bibliography.md#ref98)); the user types other hours in the table.

### 5.2 Scenario Reduction


The Workbench can limit the number of scenarios. All the climate scenarios are kept; of the hazard events, the most probable ones stay up to the limit. An event left out becomes a year without that event: the events kept keep their annual probabilities, and the year without any event, kept when the list has it, takes its probability again from them (RISK-24). This is not the reduction by Kantorovich distance of Heitsch and Römisch [**[81]**](../reference/bibliography.md#ref81), which passes the probability of each scenario left out to its nearest neighbour.

---


## 6. Integration with Optimization Model


### 6.1 Hazard-Aware Capacity Constraints


Risk integrates with the Master Problem at two levels:

**Level 1 — Per-element risk coefficient (deterministic).** Each generator, battery, and investment technology receives a geographic risk coefficient \(\rho_{g} \in [0,1]\) that multiplies its availability. The coefficient is the expected share of a year the element is *in service* despite natural hazards: a rate, like a forced outage rate, and not the chance of surviving the extreme event. An existing generator or battery takes it at its **own geographic location**; a candidate technology, which the master may build at any node, takes one value per node at the **node's centroid** (below). It is computed from the annual probability of each return-period level (RISK-16) and the expected time out of service after an event of that level's intensity. That time weighs the mean restoration time of every damage state by the probability of being in it, Hazus Eq. 8-3 [**[98]**](../reference/bibliography.md#ref98), with the states of RISK-16a:

\[
\mathbb{E}\!\left[T^{down}_{g,h} \mid im\right] = \sum_{ds \in \mathcal{D}_{g,h}} P(DS = ds \mid im) \, T_{ds}(g)
\tag{RISK-17a}
\]

\[
U_{g,n,h} = \min\!\left(1,\; \frac{1}{8760} \sum_{k=1}^{K} \pi_k \, \mathbb{E}\!\left[T^{down}_{g,h} \mid im_{h,n,k}\right]\right),
\qquad
\rho_{g,n} = 1 - U_{g,n}
\tag{RISK-17b}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(T_{ds}(g)\) | h | Mean time to restore the component type of \(g\) after damage state \(ds\) (`risk.restoration_days` × 24) |
| \(\pi_k\) | 1/year | \(1/RP_k - 1/RP_{k+1}\), with \(1/RP_{K+1} = 0\) (RISK-16) |
| \(im_{h,n,k}\) | hazard-specific | Intensity of hazard \(h\) at the location \(n\) of the element for \(RP_k\) |
| \(U_{g,n,h}\) | \([0, 1]\) | Expected share of a year the element is out of service because of hazard \(h\) |

\(U_{g,n}\) combines the hazards' \(U_{g,n,h}\) with the Workbench's combination method (independent hazards by default: \(U = 1 - \prod_h (1 - U_h)\)). Events more frequent than the first return period of the hazard data do not count. A wildfire has no return period and is an event: \(\min(1, \lambda_n d_g)\) (RISK-12b) is its annual probability of complete damage, so its term is \(U_{g,n,h} = \min(1, \lambda_n d_g) \, T_{complete}(g) / 8760\). An intensity without return period of any other hazard is no event and does not count.

The restoration times are the means of the normal restoration functions of Hazus 6.1 Table 8-27 [**[98]**](../reference/bibliography.md#ref98), and for transmission lines the repair of a failed transmission support structure, \(\mathcal{N}(72\,\text{h}, 36\,\text{h})\), of Ouyang and Dueñas-Osorio [**[99]**](../reference/bibliography.md#ref99):

| Component types | Source row | Slight | Moderate | Extensive | Complete |
|-----------------|------------|--------|----------|-----------|----------|
| `substation`, `transformer` | Electric Substations | 1.0 d | 3.0 d | 7.0 d | 30 d |
| every generating, storage or conversion type (`solar_pv`, `wind_turbine`, `diesel_gen`, `gas_turbine`, `hydroelectric`, `biomass`, `otec`, `battery`, `electrolyzer`, and any type the table does not list) | Generation Facilities | 0.5 d | 3.6 d | 22 d | 65 d |
| `transmission_line` | Transmission tower repair | 3.0 d | 3.0 d | 3.0 d | 3.0 d |

- \(T_{ds}\) is the mean \(\mu\) of the normal restoration function. A time cannot be negative, and the expectation of the truncated time, \(\mathbb{E}[\max(T, 0)] = \mu\,\Phi(\mu/\sigma) + \sigma\,\varphi(\mu/\sigma)\), is within 0.5 % of \(\mu\) for every row except the moderate and extensive states of generation facilities, where \(\sigma \approx \mu\): 3.9 d instead of 3.6 d and 23.6 d instead of 22 d.
- Ouyang and Dueñas-Osorio give one repair time per failed tower, which is either failed or standing. A line takes it for every damage state its curves have.
- The table is data. `risk.restoration_days` (component type → damage state → days) replaces the values of the components and states it lists; the others keep the table's.
- A restoration time is the outage of one element restored by its own crew. The time a region waits for crews after a widespread event is not in it.

The coefficient multiplies the unit's availability in every hour, in the master problem and in the dispatch:

\[
a_{g,n,t} = \rho_{g,n} \cdot a^{prof}_{g,n,t} \cdot o_{g,n,t}
\tag{RISK-18a}
\]

for existing generators and batteries, candidate technologies and battery technologies, and the units the master builds or keeps past their lifetime. The hour of a disaster is not known when a year is planned or dispatched, so the coefficient spreads the outage over the year: the unit gives its expected output in every hour. Whatever reads the availability reads it with the coefficient: the output limits (GEN-1a, BAT-1), the reserve a unit can hold, the curtailment, the initial renewable share and the firm capacity of the adequacy rule (CAP-4), which does not apply it again. The minimum output of a committed generator is multiplied by \(\rho\) too, since the units out of service have none; otherwise a unit with `min_power` above \(\rho\) could never run. The energy capacity of a battery, the investment cost and the unit's fixed costs are not changed. The coefficient is the `risk_coefficient` list (per node) of each generator, battery, technology and battery technology, default 1.0; it counts only at the nodes where the unit has capacity or may be built.

The mean output is what the coefficient represents. It does not represent the loss of many units at the same time, nor the cost of repairing them.

| Symbol | Units | Description |
|--------|-------|-------------|
| \(\rho_{g}\) | \([0, 1]\) | Risk coefficient: expected share of the year element \(g\) is in service at its location |
| \(a^{prof}_{g,n,t}\) | \([0, 1]\) | Availability profile (`Availability`; 1 without one) |
| \(o_{g,n,t}\) | \([0, 1]\) | Factor of the scheduled interruptions (1 outside their windows) |

This applies identically to existing units and new investment technologies. A coastal gas plant with \(\rho = 0.82\) gives 82 % of the power it would give elsewhere, so the plan builds more at risky locations or prefers safer ones, and the dispatch finds the same.

**Coefficients of the candidate technologies.** The Workbench's Apply step gives every technology and battery technology of each system (`systems.<name>.technologies` and `battery_technologies`) a `risk_coefficient` list with one value per node of that system, in node order: \(\rho_{g,n} = 1 - U_{g,n}\) of RISK-17b with the hazard intensities at the centroid of node \(n\), which the Workbench queries for every node. The component type of a battery technology is `battery`; a generation technology takes the type of its fuel, the rule of the existing generators. The value does not need an element of that type at the node. A node without a centroid or without hazard data keeps 1.0. The values are written into the project's configuration, which the project file saves; the configuration converter expands them from nodes to buses, and the units the master builds inherit the coefficient of their technology. This follows GenX's `Derating_Factor` per resource and zone [**[14]**](../reference/bibliography.md#ref14) and temoatools [**[110]**](../reference/bibliography.md#ref110), which derate the new capacity of a region by the hazard where it is built.

**Level 2 — Hazard scenarios (stochastic). Not implemented in the optimization.** In the design, discrete disaster events with per-element damage fractions enter the stochastic Master Problem as scenarios:

\[
C^{avail}_{g,n,y,h} = C^{cumul}_{g,n,y} \cdot \left(1 - \phi^{damage}_{g,n,h}\right)
\tag{RISK-18b}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(C^{cumul}_{g,n,y}\) | MW | Cumulative installed capacity of generator \(g\) at node \(n\) in year \(y\) |
| \(\phi^{damage}_{g,n,h}\) | \([0, 1]\) | Damage fraction for generator \(g\) at node \(n\) under hazard scenario \(h\) |
| \(C^{avail}_{g,n,y,h}\) | MW | Available capacity after damage |

The damage fraction is derived from fragility functions (RISK-12) evaluated at the specific hazard intensity of scenario \(h\). Level 1 captures expected risk (continuous derating); Level 2 would capture extreme events (discrete scenarios). `risk.hazard_scenarios` are generated and used by the Workbench only.

### 6.2 Recovery Dynamics

!!! note "Not implemented"
    No model applies RISK-19: neither the optimization nor the Workbench, whose scenarios hold their degraded capacity for their whole recovery (Section 7). It is a design reference.

Following a disaster event in year \(y_0\), damaged components are progressively restored over a recovery period. The available capacity in subsequent years accounts for both damage and recovery:

\[
C^{avail}_{g,n,y_0+k,h} = C^{cumul}_{g,n,y_0+k} \cdot \min\!\left(1,\; \frac{k}{\tau^{recov}_h}\right)
\tag{RISK-19}
\]

for \(k = 0, 1, \ldots, \tau^{recov}_h\), where:

| Symbol | Units | Description |
|--------|-------|-------------|
| \(k\) | years | Years elapsed since the disaster event |
| \(\tau^{recov}_h\) | years | Recovery time for hazard scenario \(h\) |

At \(k = 0\), the capacity is fully damaged (multiplied by 0); at \(k = \tau^{recov}_h\), it is fully restored. The linear recovery model is a first-order approximation; more detailed models can use S-curve or exponential recovery profiles.

### 6.3 Insurance Cost Integration

!!! note "Not implemented"
    No insurance cost is added to any objective; RISK-20 is a design reference.

Risk-exposed components incur additional operational expenditure in the form of insurance premiums or self-insurance reserves. The annual insurance cost is proportional to the replacement cost and the composite risk index:

\[
C^{insur}_{g,n} = \mu^{insur} \cdot C^{repl}_{g,n} \cdot CRI_n
\tag{RISK-20}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(\mu^{insur}\) | -- | Insurance rate (fraction of replacement cost per year) |
| \(C^{repl}_{g,n}\) | \$ | Full replacement cost of generator \(g\) at node \(n\) |
| \(CRI_n\) | -- | Composite risk index at node \(n\) (from RISK-17) |

In the design, this cost would be added to the annual operational cost in the objective, giving the optimizer an incentive to avoid concentrating investments in high-risk locations.

### 6.4 VOLL-Differentiated Load Shedding


The standard formulation uses a single Value of Lost Load (VOLL) penalty for all unserved demand. Risk-aware planning differentiates by sector to reflect heterogeneous economic impacts [**[84]**](../reference/bibliography.md#ref84):

\[
C^{ls} = \sum_{n \in \mathcal{N}} \sum_{t \in \mathcal{T}} \sum_{k \in \mathcal{K}_{sector}} VOLL_k \cdot LS_{n,t,k}
\tag{RISK-21}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(VOLL_k\) | \$/MWh | Value of lost load for sector \(k\) |
| \(LS_{n,t,k}\) | MW | Load shedding at node \(n\), time \(t\), sector \(k\) |
| \(\mathcal{K}_{sector}\) | -- | Set of demand sectors (residential, commercial, industrial, critical) |

Typical VOLL values:

| Sector | VOLL (\$/MWh) | Rationale |
|--------|--------------|-----------|
| Residential | 5,000 | Inconvenience, food spoilage |
| Commercial | 25,000 | Lost revenue, productivity |
| Industrial | 15,000 | Process interruption, material waste |
| Critical (hospitals, water) | 100,000 | Life safety, public health |

The sectoral VOLL creates a shedding priority: residential load is shed before industrial, and industrial before critical.

No setting holds these values and nothing in ESFEX prices unserved demand with them: RISK-21 is a design reference. In the operational dispatch, sector-differentiated shedding uses the system's `electric_demand` sectors with their `criticality` and the `criticality_penalties` weights applied to `penalties.loss_of_load` (see [Operational Dispatch](operational-dispatch.md)).

---


## 7. Resilience Metrics


The Workbench (`ResilienceAnalyzer`) evaluates the existing system under the hazard scenarios of Section 5 by enumeration of capacity states, the method of Billinton and Allan [**[109]**](../reference/bibliography.md#ref109): each scenario is a state of available capacity that lasts its recovery, set against the hourly load of one year. It does not re-dispatch the optimization model: the network, the storage energy and the unit constraints are not in it.

### 7.1 Capacity States and Their Drop and Duration


The elements are the existing generators and batteries with coordinates, at their rated power. Variable renewables count with their nameplate capacity, not their hourly availability. In scenario \(s\), each element keeps the share of its capacity the scenario leaves:

\[
C_0 = \sum_g C_g, \qquad
C_s = \sum_g C_g \left(1 - \phi^{damage}_{g,s}\right), \qquad
\Lambda_s = C_0 - C_s, \qquad
E_s = D_s
\tag{RISK-22}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(C_g\) | MW | Rated power of element \(g\) |
| \(\phi^{damage}_{g,s}\) | \([0, 1]\) | Damage fraction of \(g\) in scenario \(s\) (RISK-17c; 0 when the scenario does not name it) |
| \(C_0\), \(C_s\) | MW | Intact capacity and capacity available in scenario \(s\) |
| \(D_s\) | h | Recovery of the scenario (`recovery_hours`, at most 8,760 h) |
| \(\Lambda_s\), \(E_s\) | MW, h | Drop of available capacity and duration of the degraded state |

\(\Lambda_s\) and \(E_s\) are the \(\Lambda\) (how low the system falls) and \(E\) (how long it stays in the degraded state) of the \(\Phi\Lambda E\Pi\) metrics of Panteli et al. [**[73]**](../reference/bibliography.md#ref73), with the available generation capacity as the measure of performance. The Workbench shows \(\Lambda_s\) in MW and as a share of \(C_0\). The capacity stays at \(C_s\) for the whole of \(D_s\) and is then restored at once: the duration is the expected downtime of the damaged elements, not a recovery curve, so the \(\Phi\) and \(\Pi\) (rates of degradation and recovery) are not computed.

### 7.2 LOLE, LOLP and EENS


The outage of scenario \(s\) starts at an hour drawn uniformly over the year. In a year with the event, the expected hours with load above the available capacity and the expected energy not supplied are

\[
LOLE_s = \frac{D_s}{N} \sum_{t=1}^{N} \mathbb{1}\!\left[L_t > C_s\right], \qquad
EENS_s = \frac{D_s}{N} \sum_{t=1}^{N} \max\!\left(0,\; L_t - C_s\right)
\tag{RISK-23}
\]

The scenarios are independent events with annual probabilities \(\pi_s\), so the expected annual quantities add up. The rest of the year, a share \(\tau_0\) of it, the system is intact and is short wherever the load exceeds \(C_0\):

\[
\tau_0 = \max\!\left(0,\; 1 - \sum_s \frac{\pi_s D_s}{8760}\right), \qquad
LOLE = \sum_s \pi_s \, LOLE_s + \tau_0 \, \frac{8760}{N} \sum_t \mathbb{1}\!\left[L_t > C_0\right],
\]
\[
EENS = \sum_s \pi_s \, EENS_s + \tau_0 \, \frac{8760}{N} \sum_t \max\!\left(0,\; L_t - C_0\right), \qquad
LOLP = \frac{LOLE}{8760}
\]

| Symbol | Units | Description |
|--------|-------|-------------|
| \(L_t\) | MW | Hourly demand of the first year of the nodes' demand files (rows 0-8759), summed over the nodes of every system |
| \(N\) | -- | Hours of that load (8,760) |
| \(\pi_s\) | 1/year | Annual probability of scenario \(s\) (RISK-17c) |
| \(LOLE\) | h/year | Loss of load expectation |
| \(EENS\) | MWh/year | Expected energy not supplied |
| \(LOLP\) | -- | Share of the year with load above the available capacity |

- The year without any event (RISK-24) and the scenarios that drop no capacity add nothing beyond the intact term, which is 0 when \(C_0\) covers the peak load.
- The expected annual EENS of independent hazards is the sum of each hazard's, \(\mathbb{E}\left[\sum_h EENS_h\right] = \sum_h \mathbb{E}[EENS_h]\). Two events overlapping in time are counted as if they did not, a second-order term at annual probabilities of a few percent.
- The runner stacks the years of a demand file in rows \([y \cdot 8760, (y+1) \cdot 8760)\), so the load is the first planning year; a one-year file is that year.

---


## 8. Post-Optimization Stress Testing


### 8.1 Scenario Enumeration


!!! note "Not implemented as re-dispatch"
    ESFEX does not re-run the dispatch under hazard scenarios. The Workbench (`ResilienceAnalyzer`) evaluates the metrics of Section 7 from the scenarios, the existing elements' rated power and the hourly demand of the first year, by capacity-state enumeration. The procedure below is the design reference.

Given an optimal investment plan \(I^*\) from the Master Problem, post-optimization stress testing fixes the investment decisions and re-dispatches the system under each hazard scenario:

**For each scenario \(s = 1, \ldots, S_{stress}\):**

\[
\min_{P, E, L, \ldots} \; C^{op}_s \qquad \text{subject to operational constraints with } C^{avail}_{g,n,y,s}
\]

where:

- Investment variables are fixed: \(I = I^*\) (no new capacity additions allowed).
- Generator capacities are reduced according to (RISK-18) using the damage fractions of scenario \(s\).
- Recovery dynamics (RISK-19) apply for multi-year scenarios.
- All other operational constraints (power balance, generator limits, battery dynamics, transmission) remain active.

This produces a distribution of operational costs and reliability outcomes across the stress scenarios.

### 8.2 Monte Carlo Aggregation


The stress test results are aggregated using standard risk statistics:

\[
NPV_{risk} = \frac{1}{S_{MC}} \sum_{s=1}^{S_{MC}} NPV_s
\tag{RISK-26}
\]

| Statistic | Formula | Description |
|-----------|---------|-------------|
| Expected NPV | \(\mathbb{E}[NPV] = \sum_s \pi_s \cdot NPV_s\) | Probability-weighted average net present value |
| VaR at \(\alpha\) | \(VaR_\alpha = \mathrm{quantile}(NPV_{samples},\, \alpha)\) | Cost not exceeded with probability \(\alpha\) |
| CVaR at \(\alpha\) | \(CVaR_\alpha = \mathbb{E}\!\left[NPV \mid NPV \geq VaR_\alpha\right]\) | Expected cost in the worst \((1-\alpha)\) fraction |
| Maximum loss | \(\max_s NPV_s\) | Worst-case cost across all scenarios |
| Standard deviation | \(\sigma = \sqrt{\mathbb{E}[(NPV - \mathbb{E}[NPV])^2]}\) | Spread of the cost distribution |

The risk profile is visualized as a histogram of \(NPV_s\) values overlaid with VaR and CVaR markers.

### 8.3 Monte Carlo Uncertainty Propagation (ISO/IEC 31010 B.11)


Beyond stress testing of fixed investment plans, the Risk Workbench performs full Monte Carlo uncertainty propagation (ISO/IEC 31010 B.11) through the fragility-to-EAL pipeline. The `CompositeRiskAssessment.monte_carlo_eal()` method jointly perturbs two independent uncertainty sources:

**Epistemic uncertainty** (knowledge uncertainty in fragility parameters):

\[
\beta'_i = \beta_i \cdot (1 + \epsilon^{ep}_i), \qquad \epsilon^{ep}_i \sim \mathcal{N}(0, \sigma^2_{ep})
\tag{RISK-26b}
\]

where \(\beta_i\) is the logarithmic standard deviation of the fragility curve and \(\sigma_{ep}\) is the epistemic coefficient of variation (default: 0.15).

**Aleatory uncertainty** (natural variability in hazard intensity):

\[
IM'_{h,n} = IM_{h,n} \cdot (1 + \epsilon^{al}_{h,n}), \qquad \epsilon^{al}_{h,n} \sim \mathcal{N}(0, \sigma^2_{al})
\tag{RISK-26c}
\]

where \(\sigma_{al}\) is the aleatory coefficient of variation (default: 0.20).

For each of \(N_{MC}\) samples (default: 1000), the full fragility evaluation and EAL computation pipeline is executed with perturbed parameters. The output is a `MonteCarloRiskResult` containing:

| Statistic | Formula | Description |
|-----------|---------|-------------|
| \(\mathbb{E}[EAL]\) | Mean of samples | Expected annual loss |
| \(\sigma_{EAL}\) | Standard deviation | Uncertainty spread |
| \(EAL_{p5}, EAL_{p50}, EAL_{p95}\) | Percentiles | Confidence bounds |
| \(\mathrm{VaR}_\alpha\) | \(\alpha\)-quantile | Value-at-Risk |
| \(\mathrm{CVaR}_\alpha\) | Mean above VaR | Conditional Value-at-Risk |
| Dominant uncertainty | Variance decomposition | Epistemic vs. aleatory identification |

The dominant uncertainty source is identified by comparing two restricted Monte Carlo runs: one perturbing only fragility \(\beta\) (epistemic) and one perturbing only hazard IM (aleatory). The source with higher variance in EAL is flagged as dominant.

### 8.4 OAT Sensitivity Analysis (ISO/IEC 31010 B.10)


Complementing the global Sobol analysis (Section 8.5), the Risk Workbench provides a One-At-a-Time (OAT) sensitivity sweep for rapid tornado diagram construction. The `sensitivity_sweep()` method varies five key parameters across their plausible ranges while holding others at baseline values:

| Parameter | Low Bound | High Bound | Description |
|-----------|-----------|------------|-------------|
| CVaR \(\alpha\) | 0.80 | 0.99 | Confidence level |
| CVaR \(\lambda\) | 0.0 | 1.0 | Risk-aversion weight |
| Fragility \(\beta\) scale | 0.7 | 1.3 | Multiplier on all fragility dispersions |
| Hazard IM scale | 0.8 | 1.2 | Multiplier on all intensity measures |
| Combination method | independent | copula / MCDA | Multi-hazard combination approach |

For each parameter, the total EAL is computed at both bounds, producing a swing \(\Delta EAL = |EAL_{high} - EAL_{low}|\). The results feed the existing `SensitivityTornadoChart`, which ranks parameters by their impact on the output — the parameter with the largest swing has the greatest influence on risk estimates.

### 8.5 Sobol Sensitivity Indices


Variance-based global sensitivity analysis [**[11]**](../reference/bibliography.md#ref11), [**[12]**](../reference/bibliography.md#ref12) decomposes the variance of a model output \(Y\) (e.g., total system cost) into contributions from individual input factors \(X_i\) and their interactions.

**First-order Sobol index** (main effect of \(X_i\)):

\[
S_i = \frac{V\!\left[\mathbb{E}\!\left[Y \mid X_i\right]\right]}{V[Y]}
\tag{RISK-27}
\]

**Total-order Sobol index** (main effect plus all interactions involving \(X_i\)):

\[
S_{Ti} = 1 - \frac{V\!\left[\mathbb{E}\!\left[Y \mid X_{\sim i}\right]\right]}{V[Y]}
\tag{RISK-28}
\]

| Symbol | Description |
|--------|-------------|
| \(V[Y]\) | Total variance of the model output |
| \(V[\mathbb{E}[Y \mid X_i]]\) | Variance of the conditional expectation of \(Y\) given \(X_i\) |
| \(X_{\sim i}\) | All input factors except \(X_i\) |
| \(S_i\) | First-order index: fraction of variance explained by \(X_i\) alone |
| \(S_{Ti}\) | Total-order index: fraction of variance involving \(X_i\) in any interaction |

The difference \(S_{Ti} - S_i\) quantifies the importance of interactions involving \(X_i\). Input factors are typically: hazard intensities, fragility parameters, demand growth, fuel prices, technology costs, and climate scenario parameters. The Sobol analysis guides scenario design by identifying which uncertainties most affect investment decisions.

---


## 9. Risk Evaluation & ALARP Classification (ISO 31000 §6.5)


### 9.1 ALARP Framework


Following ISO 31000:2018 §6.5, risk evaluation classifies each node's risk level against predefined criteria to determine whether risk treatment is required. The ALARP (As Low As Reasonably Practicable) framework defines three regions:

1. **Negligible region** — Risk is broadly acceptable; no action required.
2. **Tolerable (ALARP) region** — Risk should be reduced if reasonably practicable. Split into "tolerable low" and "tolerable high" sub-bands.
3. **Intolerable region** — Risk is unacceptable; mandatory risk treatment required.

### 9.2 Risk Criteria Thresholds


`evaluate_risk_criteria()` takes the thresholds as an optional `criteria` dict with the keys below; the Workbench uses the defaults (they are not part of the YAML configuration):

| Criterion | Key | Default | Unit |
|-----------|----------------|---------|------|
| EAL negligible | `eal_negligible` | 1,000 | \$/year |
| EAL tolerable | `eal_tolerable` | 50,000 | \$/year |
| EAL intolerable | `eal_intolerable` | 500,000 | \$/year |
| Composite risk low | `composite_risk_low` | 0.01 | probability |
| Composite risk medium | `composite_risk_medium` | 0.05 | probability |
| Composite risk high | `composite_risk_high` | 0.15 | probability |

### 9.3 Classification Algorithm


The `evaluate_risk_criteria()` function classifies each node based on both EAL and composite risk:

\[
\text{class}(n) = \begin{cases}
\text{intolerable} & \text{if } EAL_n \geq T_{intolerable} \text{ or } R_n \geq T_{high} \\
\text{tolerable\_high} & \text{if } EAL_n \geq T_{tolerable} \text{ or } R_n \geq T_{medium} \\
\text{tolerable\_low} & \text{if } EAL_n \geq T_{negligible} \text{ or } R_n \geq T_{low} \\
\text{negligible} & \text{otherwise}
\end{cases}
\]

Each classification carries an `action_required` flag (true for `intolerable` and `tolerable_high`) and a justification string explaining the basis. In the Risk Workbench GUI, table rows are color-coded:

| Classification | Color | Action |
|---------------|-------|--------|
| Negligible | Green | Monitor only |
| Tolerable low | Yellow | Reduce if practicable |
| Tolerable high | Orange | Active risk reduction |
| Intolerable | Red | Mandatory treatment |

---


## 10. ISO 31000 §6.7 Structured Reporting


The `ISOReportGenerator` class produces ISO 31000 §6.7 compliant structured HTML reports with embedded CSS, suitable for stakeholder communication and audit documentation. The report contains nine sections:

1. **Executive Summary** — Top risks by EAL, total portfolio EAL, overall resilience score, number of intolerable nodes.
2. **Context & Scope** — Geographic scope, number of nodes, stakeholders, applicable standards, risk criteria thresholds.
3. **Risk Identification** — Hazard types assessed, number of hazard maps, data sources, exposed infrastructure inventory.
4. **Risk Analysis** — Per-element EAL breakdown, fragility model parameters, uncertainty characterization (epistemic vs. aleatory), combination method used.
5. **Risk Evaluation** — ALARP classification table with color-coded risk bands, nodes requiring action, justification for each classification.
6. **Resilience Assessment** — LOLE, LOLP and EENS under the hazard scenarios (RISK-23), intact capacity, peak demand and the probability of a year without any event (RISK-24), and each scenario's drop \(\Lambda\) and duration \(E\) (RISK-22).
7. **Risk Treatment Recommendations** — Auto-generated recommendations based on classification: intolerable nodes receive mandatory mitigation actions, tolerable nodes receive cost-benefit guidance.
8. **Monitoring & Review** — Key parameters to track over time, recommended review schedule, triggers for re-assessment.
9. **Appendices** — Methodology description, complete data source inventory, sensitivity analysis results, Monte Carlo statistics.

The report is generated from the `ExportApplyPanel` in the Risk Workbench via the "ISO Report (HTML)" button and saved to a user-selected file path.

---


## 11. Data Sources


### 11.1 Hazard Fetchers


The Workbench reads each hazard from a published global hazard map at the coordinates of every element (`esfex.models.hazard_assessment`). Every map is the output of a probabilistic hazard model; no intensity is estimated from event catalogues or records. The Workbench asks for the return periods 10, 25, 50, 100, 250, 500 and 1000 years; each source answers with the periods it holds or derives, given in the last column. A period between two of a source's periods is interpolated linearly in the logarithms of the period and of the intensity, as CLIMADA's `local_exceedance_intensity` does [**[107]**](../reference/bibliography.md#ref107); an intensity of zero at one end makes the interpolated value zero.

| Hazard (id) | Source (`source`), licence, download | Intensity and how it is obtained | Return periods |
|-------------|--------------------------------------|----------------------------------|----------------|
| Earthquake (`earthquake`) | GEM Global Seismic Hazard Map v2023.1, PGA on rock for 475 years (`gem`) [**[100]**](../reference/bibliography.md#ref100); CC BY-NC-SA 4.0; 35 MB once | PGA (g) of the map's 0.05° cell; the other periods by the Eurocode 8 law \(a(RP) = a_{475}\,(RP/475)^{1/3}\) [**[106]**](../reference/bibliography.md#ref106) | asked ones and 475 |
| Earthquake (`earthquake`) | The user's PGA rasters, one per return period (`user_raster`, `pga_rasters`) | PGA (g) of the raster's cell. With one raster, the Eurocode 8 law from its period; with several, log-log interpolation between them and the slope of the end segments beyond | asked ones and the rasters' |
| Tropical cyclone (`cyclone`) | STORM constant-climate return-period maps, as GeoTIFFs (`storm`) [**[101]**](../reference/bibliography.md#ref101); public domain (CC0 data, CC-PDDC record); 17 MB per period needed | 3-second gust (m/s) at 10 m: STORM's 10-minute mean wind of the 0.1° cell × 1.38, the off-sea gust factor \(G_{3,600}\) of WMO/TD-No. 1555 Table 1.1 [**[102]**](../reference/bibliography.md#ref102) | asked ones (STORM holds 10 to 90 by 10, 100 to 900 by 100, 1000 to 10,000 by 1000) |
| Riverine flood (`flood`) | WRI Aqueduct Floods v2, riverine maps (`aqueduct`) [**[103]**](../reference/bibliography.md#ref103); CC BY 4.0; a few pixels read per location | Inundation depth (m) of the 30″ cell. Historical baseline (EUWATCH forcing, 1960–1999) by default; with a climate scenario, the mean of the five GCM maps, as WRI averages them | asked ones within 2 to 1000 |
| Coastal flooding with sea level rise (`sea_level_rise`) | WRI Aqueduct Floods v2, coastal maps (`aqueduct`) [**[103]**](../reference/bibliography.md#ref103); CC BY 4.0; a few pixels read per location | Inundation depth (m) of the 30″ cell. Historical baseline by default; with a climate scenario, the sea level rise percentile `slr_percentile` (50 by default; 5 and 95 also) and `subsidence` (off by default) | asked ones within 2 to 1000 |
| Tsunami (`tsunami`) | Global Tsunami Model PTHA from earthquake sources (`gtm`) [**[104]**](../reference/bibliography.md#ref104); CC BY 4.0; 7 MB once, with the Natural Earth 1:10m coastline [**[108]**](../reference/bibliography.md#ref108), public domain, 7 MB once | Run-up (m) of the nearest offshore point of the model, for a location within 10 km of the coastline (the inland reach of ThinkHazard! [**[105]**](../reference/bibliography.md#ref105)); 0 beyond it | 10, 50, 100, 200, 500, 1000, 2500 |
| Wildfire (`wildfire`) | GFED5.1 burned area, 2002-2022 (`gfed5`) [**[94]**](../reference/bibliography.md#ref94), [**[95]**](../reference/bibliography.md#ref95); CC BY 4.0; 305 MB once | Annual burn probability (1/year), without return period: mean share of the burnable land of the 0.25° cell that burns per year, cropland burning left out (RISK-12b) | none |
| Volcanic ashfall (`volcanic`) | The user's ash-thickness rasters (mm), one per return period (`user_raster`, `ash_rasters`) | Thickness (mm) of the raster's cell, log-log interpolation between the rasters, no extrapolation. Without rasters the hazard is not assessed and is not fetched | the rasters' |

A climate scenario is given as an SSP (`ssp`, with `year`). The Aqueduct maps hold RCP4.5 and RCP8.5 for 2030, 2050 and 2080: SSP1-2.6 and SSP2-4.5 take RCP4.5, SSP3-7.0 and SSP5-8.5 take RCP8.5, and the year takes the nearest time slice; the hazard map's metadata names the scenario and slice used. The Workbench sets the scenario and year for both Aqueduct hazards in **Hazard Data**.

**The GEM map's licence is non-commercial (CC BY-NC-SA 4.0).** The Workbench asks the user to accept it before the first download; from Python, `fetch(..., accept_licence=True)`. Without that, the earthquake fetch raises `HazardDataError` naming the licence and downloads nothing. The user's own PGA rasters need no licence.

**A query that fails is not data.** A location without data is left out of the hazard map and listed in its metadata, and nothing is cached for it, so the next fetch asks again; a source that gives data for no location raises `HazardDataError`, and the Workbench then names the hazard and its error and assesses without it. The metadata say how every zero and every gap arose:

- `failed_nodes`: an Aqueduct read that failed, with its error.
- `no_coverage_nodes`: outside the map (the sea for GEM and Aqueduct, a no-value cell of a user raster). Left out, not 0.
- `dry_nodes` (Aqueduct): a covered cell with a depth of 0 at every period, a real 0.
- `below_storage_threshold` (STORM): the periods at which the cell has no value. STORM stores winds of 18 m/s or more, so these are winds below that, taken as 0.
- `beyond_inland_reach_nodes` (tsunami): farther than 10 km from the coastline, a real 0. `nearest_point_km` gives each location's distance to the model point whose run-up it takes and `coast_km` its distance to the coastline. The model's run-ups lie between 0.1 m (meaning 0.1 m or less) and 20 m (20 m or more).

The downloads are checked against their published MD5 checksums. Only small results are kept in the cache, `~/.cache/esfex/hazards/`: the GEM map as a 6 MB grid, each STORM period as a grid of about 1.5 MB, the tsunami points and coastline as 0.5 and 3 MB arrays, the GFED5.1 burn probability under 1 MB, and one small file per location for the Aqueduct maps. Later fetches need no network. A location whose cell has no burnable land has no wildfire value and is listed in `metadata["no_burnable_land_nodes"]`.

The values are those of one map cell or point. A cell averages its area, and the tsunami run-up of an open-coast point may differ from the one inside a bay or an estuary. A site-specific hazard study enters through the user rasters (earthquake, volcanic ashfall).

### 11.2 Fragility Function Sources


| Source | Coverage | Infrastructure Types | Format |
|--------|----------|---------------------|--------|
| NHESS 2024 (Nirandjan et al.) [**[77]**](../reference/bibliography.md#ref77) | Global, 1,510+ curves | Energy, transport, water | Open-access database |
| PNNL-33587 [**[78]**](../reference/bibliography.md#ref78) | United States | Power generation, T&D | PDF report |
| FEMA HAZUS-MH | United States | Utilities, lifelines | Esri geodatabase |
| GEM Vulnerability DB | Global, ~500 functions | Buildings (seismic) | NRML XML |

### 11.3 Python Libraries


| Library | Purpose |
|---------|---------|
| `cdsapi` | Copernicus Climate Data Store (ERA5, CMIP6, GloFAS) |
| `xarray` | NetCDF / GRIB climate data processing |
| `SALib` | Sobol sensitivity analysis (Saltelli estimator) |
| `scipy.stats.multivariate_normal` | Gaussian copula for multi-hazard dependence modeling |

---


## 12. Configuration


The `risk` section of the YAML configuration is read by the Risk & Resilience Workbench. Apart from `risk_coefficient` on the elements (set per generator, battery or technology, usually by the Workbench), it does not change the optimization.

```yaml
risk:
  enabled: true
  risk_measure: cvar          # Options: expected, cvar, minimax_regret
  cvar_alpha: 0.95            # CVaR confidence level (worst 5%)
  cvar_lambda: 0.5            # Risk-aversion weight (0 = risk-neutral, 1 = pure CVaR)
  restoration_days:           # Days out of service per damage state (RISK-17a);
    substation:               # listed values replace the built-in ones
      complete: 45.0

  climate_scenarios:
    - name: ssp245
      probability: 0.4
      ssp_pathway: SSP2-4.5
      availability_suffix: _ssp245
      demand_scale: {2030: 1.05, 2040: 1.12, 2050: 1.20}
      temperature_delta: {2030: 0.8, 2040: 1.2, 2050: 1.6}
    - name: ssp585
      probability: 0.6
      ssp_pathway: SSP5-8.5
      availability_suffix: _ssp585
      demand_scale: {2030: 1.10, 2040: 1.25, 2050: 1.50}
      temperature_delta: {2030: 1.2, 2040: 2.0, 2050: 3.0}

  hazard_scenarios:
    - name: nankai_earthquake
      probability: 0.03
      hazard_type: earthquake
      affected_nodes: [0, 1]
      damage_fraction: {solar_pv: 0.8, wind: 0.3}
      recovery_hours: 26280
```

**Entry points:**

| Function / Class | Mode | Description |
|----------|------|-------------|
| `in_service()` (`types.jl`), called by the converters (`bridge/converters.py`) | Optimization | Multiplies a unit's availability by its `risk_coefficient` (RISK-18a) |
| `CompositeRiskAssessment` | Workbench | Multi-hazard risk assessment with CVaR, minimax regret, copula combination, Monte Carlo propagation, and OAT sensitivity |
| `evaluate_risk_criteria(profiles, criteria)` | Workbench | ALARP classification of nodes against configurable thresholds |
| `ResilienceAnalyzer` | Workbench | LOLE, LOLP and EENS by capacity-state enumeration; drop \(\Lambda\) and duration \(E\) per scenario (RISK-22 to RISK-24) |
| `ScenarioGenerator` | Workbench | Hazard scenarios by hazard and return period (RISK-17c), climate scenarios, and scenario reduction |
| `ISOReportGenerator` | Workbench | ISO 31000 §6.7 compliant structured HTML report generation |

---


## 13. Relationship to Other Formulations


| Feature | Status | Notes |
|---------|--------|-------|
| [Capacity Expansion](capacity-expansion.md) | Implemented | `risk_coefficient` multiplies the units' availability (RISK-18a) |
| [Stochastic Programming](stochastic-programming.md) | Not implemented | The stochastic master minimizes expected cost; no CVaR (RISK-3) or hazard scenarios |
| [Operational Dispatch](operational-dispatch.md) | Implemented | `risk_coefficient` multiplies the units' availability (RISK-18a); no re-dispatch with damaged capacities |
| [Primary Energy](primary-energy.md) | Separate feature | A fuel source disruption window (PE-1b) and scheduled outages are configured directly, not from hazard scenarios |

---


## References

The CVaR formulation follows Rockafellar and Uryasev [**[71]**](../reference/bibliography.md#ref71). The stochastic programming foundation is detailed in Birge and Louveaux [**[72]**](../reference/bibliography.md#ref72). Resilience metrics follow the framework of Panteli and Mancarella [**[73]**](../reference/bibliography.md#ref73), [**[74]**](../reference/bibliography.md#ref74). Robust optimization theory is covered by Ben-Tal et al. [**[75]**](../reference/bibliography.md#ref75). MILP investment decomposition under uncertainty follows Munoz et al. [**[76]**](../reference/bibliography.md#ref76). Fragility functions are compiled from Nirandjan et al. [**[77]**](../reference/bibliography.md#ref77) and PNNL-33587 [**[78]**](../reference/bibliography.md#ref78). Multi-hazard assessment methodology follows Watson and Etemadi [**[79]**](../reference/bibliography.md#ref79). Synthetic tropical cyclone data is from Bloemendaal et al. [**[80]**](../reference/bibliography.md#ref80). Scenario tree reduction follows Heitsch and Romisch [**[81]**](../reference/bibliography.md#ref81). Distributionally robust optimization via the Wasserstein metric is treated by Esfahani and Kuhn [**[82]**](../reference/bibliography.md#ref82). Volcanic hazard impacts on critical infrastructure are reviewed by Wilson et al. [**[83]**](../reference/bibliography.md#ref83). Sector-differentiated VOLL estimates follow the Brattle Group study [**[84]**](../reference/bibliography.md#ref84). Damage ratios, restoration times and the expected downtime follow the Hazus 6.1 Earthquake Model Technical Manual [**[98]**](../reference/bibliography.md#ref98); transmission lines take the tower repair time of Ouyang and Dueñas-Osorio [**[99]**](../reference/bibliography.md#ref99). Sobol sensitivity analysis follows Sobol [**[11]**](../reference/bibliography.md#ref11) and Saltelli et al. [**[12]**](../reference/bibliography.md#ref12).

**ISO standards compliance:**

- ISO 31000:2018 — Risk management: Guidelines (risk assessment process, ALARP framework §6.5, structured reporting §6.7)
- ISO/IEC 31010:2019 — Risk assessment techniques (Monte Carlo B.11, sensitivity analysis B.10, copula B.16)
- ISO 22372:2025 — Security and resilience: Urban resilience (four adaptive capacities framework)

See the [full bibliography](../reference/bibliography.md) for complete citation details.
