# Near-Optimal Alternatives

The cost-optimal plan answers *what should we build?* with a single deterministic recipe. In practice, multiple investment portfolios sit within a few percent of that cost. **MGA** and **SPORES** systematically map this near-optimal space — turning a point estimate into a portfolio of feasible options that stakeholders can compare on their own terms (cost, equity, footprint, exposure to specific technologies).

ESFEX implements both methods. They share the cost-slack envelope \(Z \leq (1+\varepsilon) C^*\) but answer different questions:

- **[MGA](#mga-classical-hop-skip-jump-loop)** (Modeling to Generate Alternatives [**[8]**](../reference/bibliography.md#ref8)) — runs a single diversity objective \(K\) times. Each iteration minimises the builds, each weighted by the number of earlier plans that used it. Good for "surprise me, show me \(K\) different plans."
- **[SPORES](#spores-per-objective-sweep)** (Spatially-explicit Practically Optimal REsultS [**[7]**](../reference/bibliography.md#ref7)) — solves a list of objectives in turn. Its own, `capacity_scores`, gives \(K\) alternatives, each minimising the builds weighted by scores computed from the plans before it; `min_total_build` gives the smallest portfolio under the cost cap.

A [decision matrix](#when-to-use-which) at the end of this tutorial helps you choose.

---

## Concept Recap

For every method:

1. Solve the cost-optimal Master Problem \(\to\) \(C^*\), \(x_0^*\).
2. Add the near-optimal constraint \(Z \leq (1 + \varepsilon) \cdot C^*\) to the model. The constraint persists across all subsequent solves.
3. Generate \(K\) alternative plans, each respecting the cost cap.

What changes between the methods is the **objective function** in step 3. The full LP formulation is in [Capacity Expansion § 15](../formulation/capacity-expansion.md#15-mgaspores-near-optimal-alternative-exploration); this tutorial focuses on the user-facing workflow.

---

## MGA — Classical Hop-Skip-Jump Loop

In the Hop-Skip-Jump formulation of DeCarolis [**[8]**](../reference/bibliography.md#ref8) (after Brill et al. [**[113]**](../reference/bibliography.md#ref113)), every iteration \(k\) minimises the builds, each weighted by the number of earlier plans that used it. The weight \(w_i\) of investment variable \(i\) (the MW built in one investment period at one site of a candidate technology, at one site of a battery technology, or on one corridor) counts the plans in \(\{x_0^*, \ldots, x_{k-1}^*\}\) that built more than `investment_threshold` MW of it. Builds no earlier plan used cost the objective nothing, so the next plan moves to them where the cost slack allows.

### Step 1: Enable MGA in the YAML

```yaml
master_problem:
  mga:
    enabled: true
    method: mga                # classical Hop-Skip-Jump (default)
    num_alternatives: 10       # generate 10 alternatives beyond the cost-optimal
    slack_fraction: 0.05       # allow up to 5% cost increase
    investment_threshold: 0.1  # MW a plan builds for HSJ to count the build as used
```

### Step 2: Run

```bash
esfex run -c my_system.yaml
```

A single Master Problem is built, the cost-optimal seed is solved, the cost cap is added, then the HSJ loop runs 10 times — re-using the same JuMP model and only swapping the objective each iteration.

### Step 3: Read the results

Alternatives are written to the run's HDF5 file (`results/my_system_<ddmmyyyy>_<HHMM>.h5`) under `/mga/`, one group `alternative_<k>` per alternative. The attributes are plain strings, so no `.decode()` is needed:

```python
from pathlib import Path

import h5py

h5_path = max(Path("results").glob("my_system_*.h5"), key=lambda p: p.stat().st_mtime)

with h5py.File(h5_path, "r") as f:
    mga = f["mga"]
    print(f"Method: {mga.attrs['method']}")                    # "mga"
    print(f"Cost optimal: ${mga.attrs['optimal_cost']/1e9:.2f}B")
    for k in sorted(mga.keys(), key=lambda k: int(k.split("_")[1])):
        alt = mga[k]
        obj = alt.attrs["objective"]
        print(f"  {k}: cost=${alt.attrs['cost']/1e9:.2f}B  objective={obj}")
```

The listing has one line per alternative: `alternative_0` is the cost-optimal plan (`objective=cost_optimal`), followed by the alternatives the loop solved, each tagged `hsj_diversity`, with its cost. `alt.attrs["diversity_objective"]` holds the value of the HSJ objective at each alternative's own plan: its builds in MW, each times its weight.

---

## SPORES — Per-Objective Sweep

SPORES solves a list of objectives in turn under the same cost-slack envelope. Its own objective, `capacity_scores`, is the SPORES loop of Lombardi et al. [**[7]**](../reference/bibliography.md#ref7), [**[111]**](../reference/bibliography.md#ref111), computed as Calliope 0.7 does: each alternative minimises every build weighted by a score, and the scores come from the plans before it. A high score pushes the next plan to build less at that site, technology or corridor. Two single-alternative objectives can be added to the same sweep:

| Symbol | Alternatives | Question it answers |
|--------|--------------|---------------------|
| `capacity_scores` | `num_alternatives` | Which different plans reach the same cost, away from the sites, technologies and corridors earlier plans built? |
| `min_total_build` | 1 | What is the *smallest* near-optimal portfolio? |
| `hsj_diversity` | 1 | Same as MGA, weighted by every plan before it (the cost-optimal one and the alternatives of any objective) |

The scores follow `scoring_algorithm`:

- `evolving_average` (default): each build is weighted by the inverse of its relative change from the mean of the plans before it; builds that stay close to their mean get a large weight. The first alternative weighs 1000 every build above 0.1 times the cost-optimal plan's largest build.
- `relative_deployment`: each alternative adds to a build's score the share of its build limit the last plan used, where that share is above 0.1. Every site and corridor needs a finite build limit.

### Step 1: Enable SPORES in the YAML

```yaml
master_problem:
  mga:
    enabled: true
    method: spores                       # switch from "mga"
    objectives:                          # solved in the order listed
      - capacity_scores                  # num_alternatives alternatives
      - min_total_build                  # one alternative
    num_alternatives: 5                  # alternatives of capacity_scores
    scoring_algorithm: evolving_average  # or relative_deployment
    slack_fraction: 0.05                 # shared with MGA
```

The schema validates the configuration at load time. Three common mistakes raise an error immediately:

- `method: spores` with an empty `objectives` list — *"choose at least one of: capacity_scores, min_total_build, hsj_diversity"*.
- `method: mga` with `objectives` populated — *"objectives is only valid with method='spores'"*.
- An objective name that does not exist — the error lists the valid values.

When `enabled: false`, the validator is bypassed so YAML drafts can keep both fields populated.

### Step 2: Run

```bash
esfex run -c my_system.yaml
```

The sweep solves the objectives in the order listed, re-using one JuMP model. `capacity_scores` solves `num_alternatives` alternatives and computes the scores of the next one after each solve. If one of them is not solved, the loop stops there, since the next scores need its plan; the alternatives left are listed in `/mga/@failures` as `capacity_scores: not attempted after SPORE n`, and the sweep goes on with its next objective.

### Step 3: Read the results

```python
with h5py.File(h5_path, "r") as f:
    mga = f["mga"]
    method = mga.attrs["method"]
    objs = list(mga.attrs["objectives"])
    print(f"Method: {method}  (objectives: {objs})")
    print(f"Not solved: {list(mga.attrs['failures'])}")
    for k in sorted(mga.keys(), key=lambda k: int(k.split("_")[1])):
        alt = mga[k]
        obj = alt.attrs["objective"]
        cost = alt.attrs["cost"] / 1e9
        cost_pct = 100 * (cost - mga.attrs["optimal_cost"]/1e9) / (mga.attrs["optimal_cost"]/1e9)
        print(f"  {k}: cost=${cost:.2f}B  (+{cost_pct:.2f}% vs opt)  objective={obj}  "
              f"gini_nodes={alt.attrs['gini_nodes']:.2f}  "
              f"gini_technologies={alt.attrs['gini_technologies']:.2f}")
```

The listing has one line per alternative: `alternative_0` is the cost-optimal plan (`objective=cost_optimal`), followed by the alternatives tagged `capacity_scores` (`num_alternatives` when all are solved) and then the one tagged `min_total_build`, each with its cost, its percentage above the optimum and the two Gini coefficients of its builds.

`gini_nodes` measures how the plan's builds (MW of candidate technologies and battery power over the horizon) are shared among the nodes, each weighted by its demand, as Sasse and Trutnevyte measure the regional equity of near-optimal alternatives [**[112]**](../reference/bibliography.md#ref112): 0 when every node builds in proportion to its demand, 1 when all builds are at a node without demand. `gini_technologies` is the same among the technologies, with equal weights. Both are NaN for a plan that builds nothing.

---

## Viewing Results in the GUI

The Result Viewer's **MGA** section reads `/mga.attrs["method"]` and picks an appropriate visual encoding:

- **Robust Frontier** (top scatter): under MGA, every alternative is blue; under SPORES, each marker is coloured by its objective and the legend names them.
- **Alternative Map** (PCA / t-SNE projection): under MGA, points are coloured by cost using a Viridis ramp; under SPORES, points are coloured by objective (categorical), with the colourbar replaced by a categorical legend.
- **Cluster Tree** (annotated circular dendrogram): the middle annotation ring shows peak-RE share under MGA; under SPORES it shows the objective tag.
- **Decision Factors**, **Composition**, **Pairwise Similarity**, **Spatial Divergence**, **Deployment Pathways** — work identically for both methods; the story they tell does not depend on which generator produced each alternative.

---

## Running From Python

Both methods are accessible from the `MGAAdapter` programmatic interface. The result format is uniform, with a per-alternative `objective` tag so downstream code can dispatch on it.

```python
from esfex.bridge.adapters import MasterProblemAdapter, MGAAdapter
from esfex.config.schema import MGAConfig, SporesObjective

master = MasterProblemAdapter(config, years, base_year, demand, ...)

# Classical MGA
mga = MGAAdapter(master, MGAConfig(
    enabled=True, method="mga",
    num_alternatives=10, slack_fraction=0.05,
))
mga_result = mga.run(use_representative_days=True)

# SPORES: 5 alternatives of the scores' loop, then the smallest portfolio
spores = MGAAdapter(master, MGAConfig(
    enabled=True, method="spores",
    objectives=[
        SporesObjective.CAPACITY_SCORES,
        SporesObjective.MIN_TOTAL_BUILD,
    ],
    num_alternatives=5,
    scoring_algorithm="evolving_average",
    slack_fraction=0.05,
))
spores_result = spores.run(use_representative_days=True)

# Same shape; the `objective` key is what differs between alternatives
for r in (mga_result, spores_result):
    print(f"\nMethod: {r['method']}")
    for alt in r["alternatives"]:
        print(f"  Alt {alt['alternative_id']:>2}: "
              f"cost=${alt['cost']/1e9:.2f}B  "
              f"objective={alt['objective']}")
```

See the [MGAAdapter API reference](../api/bridge-adapters.md#mgaadapter) for the full result schema.

---

## When To Use Which

| Situation | Use MGA | Use SPORES |
|-----------|--------:|-----------:|
| Need a large sample of alternatives (\(K = 20+\)) | ✅ | ✅ (`capacity_scores`) |
| Want to surface the smallest near-optimal portfolio | — | ✅ (`min_total_build`) |
| Want each alternative to move away from what earlier plans built, by how much they built | indirect (counts builds above the threshold) | ✅ (`capacity_scores`) |
| Want to compare how evenly the alternatives spread their builds | ✅ (`gini_nodes`, `gini_technologies`) | ✅ (`gini_nodes`, `gini_technologies`) |
| Reproducing a SPORES study made with Calliope | — | ✅ (`capacity_scores`) |
| First-time exploration of an unfamiliar system | ✅ | — |
| Need both flavours in one run | mix them: `method: spores` with `[capacity_scores, hsj_diversity]` | |

**Computational cost** is similar: both methods perform one cost-optimal solve plus \(K\) near-optimal solves under the same cost cap, with the JuMP model reused across iterations. Total wall time scales as \((K+1) \cdot T_{\mathrm{master}}\) for either method.

---

## Caveats

- **The cost cap may bind.** An alternative can spend the whole slack: slack measures *how much you let the model spend*, not *how much you actually save*.
- **HSJ tries to be different from previous alternatives.** Run an HSJ loop with `num_alternatives=20` and the late alternatives can be visually similar — the search space within 5% of the optimum is not infinite.
- **The SPORES scores' loop stops at its first unsolved alternative.** The next scores need that plan; the alternatives left are listed in `/mga/@failures`.
- **Battery *energy* (MWh) is not scored by `min_total_build` or `capacity_scores`.** The mixing of MW and MWh units is intentional: power and energy have different roles in the deployment story and should not compete in the same objective. The energy investment variable is still constrained through the per-tech duration limit.

---

## Case Study: Cuba SPORES Sweep

The table below keeps the alternatives of a SPORES run on the Cuba multi-system test case (two systems, 10 nodes, 25-year horizon, 5% cost slack) whose objectives ESFEX still has. That run also solved alternatives 2–9 with objectives ESFEX no longer has or has changed since (the HSJ objective of alternatives 2–4 is now the one of DeCarolis); their rows are left out. The run predates `capacity_scores`, so none of its alternatives are in the table. The cost-optimal seed is `Alt 0`.

| Alt | Objective | Cost (B USD) | +% vs opt | Total build (GW) | Where the slack went |
|:---:|-----------|----------:|----------:|----------------:|----------------------|
| 0 | `cost_optimal` | 29.74 | — | 14.0 | seed (cost-minimising plan) |
| 1 | `min_total_build` | 30.12 | +1.28% | **12.7** | smallest portfolio — fewer MW, same demand |
| 10 | `min_total_build` | 30.11 | +1.25% | 12.7 | reaches the same minimum-build basin as `Alt 1` |

**`min_total_build` did not use the whole cost slack.** The smallest portfolio built about 9% fewer MW than the cost-optimal plan, at about 1.3% higher cost.

The MGA / SPORES section of the GUI Result Viewer colours every chart by the `objective` tag when the HDF5 reports `method = "spores"`, so this kind of comparison is one click away — no post-processing required.

---

## Further Reading

- [Mathematical formulation](../formulation/capacity-expansion.md#15-mgaspores-near-optimal-alternative-exploration) — full LP statement of every objective with tagged equations
- [SporesObjective enum](../api/config-schema.md#sporesobjective) — the canonical objective list
- [MGAAdapter API](../api/bridge-adapters.md#mgaadapter) — Python entry point
- [`run_spores` Julia entry](../api/julia-api.md#spores-phase-2) — Julia entry point, scores and dispatcher
- [HDF5 schema for `/mga/`](../reference/hdf5-output-schema.md#mgaspores-results) — per-alternative attributes and datasets
- Lombardi F, Pickering B, Colombo E, Pfenninger S. *Policy decision support for renewables deployment through spatially explicit practically optimal alternatives*. **Joule** 2020;4(10):2185–2207. [[bib]](../reference/bibliography.md#ref7)
- Lombardi F, Pickering B, Pfenninger S. *What is redundant and what is not? Computational trade-offs in modelling to generate alternatives for energy infrastructure deployment*. **Applied Energy** 2023;339:121002. [[bib]](../reference/bibliography.md#ref111)
- Sasse JP, Trutnevyte E. *Distributional trade-offs between regionally equitable and cost-efficient allocation of renewable electricity generation*. **Applied Energy** 2019;254:113724. [[bib]](../reference/bibliography.md#ref112)
- DeCarolis JF. *Using modeling to generate alternatives (MGA) to expand our thinking on energy futures*. **Energy Economics** 2011;33(2):145–152. [[bib]](../reference/bibliography.md#ref8)
- Brill ED Jr, Chang SY, Hopkins LD. *Modeling to Generate Alternatives: The HSJ Approach and an Illustration Using a Problem in Land Use Planning*. **Management Science** 1982;28(3):221–235. [[bib]](../reference/bibliography.md#ref113)
