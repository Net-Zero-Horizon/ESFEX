"""The master's LP file for the LP-level sensitivity analysis.

HiGHS reads the file (CPLEX LP format, as JuMP writes it) and solves it,
through its Python interface ``highspy``: no reader of our own. This module
only says what can be perturbed in the model and which indicators a solution
gives, by the names the master gives its variables and rows
(``master_problem.jl``). JuMP writes a name such as ``tech_inv_y1_t2[3]`` as
``tech_inv_y1_t2_3_``.

What can be perturbed:

- Objective groups, a multiplier on the cost of every variable of the group:
  the investment cost of a technology (``inv_tech_N``), of a battery
  technology's power and energy (``inv_bat_pow_N``, ``inv_bat_cap_N``) and of
  the transmission corridors (``inv_trans``), and the value of lost load
  (``op_load_shedding``).
- Right-hand-side groups, a multiplier on the limit of every row of the
  group: the annual investment budget (``cost_budget``) and the annual CO2
  budget (``co2_budget``).

The renewable target, the curtailment limit and the demand are not among
them: the first two are coefficients of their rows, whose right-hand side is
zero, and the demand is spread over rows without a name. The config mode
varies them.
"""

from __future__ import annotations

import re
from pathlib import Path

import highspy
import numpy as np

#: Indicators of a solution. Curtailment is not one: the master has no
#: variable for it (it is what is available less what is generated).
LP_KPI_NAMES = ("total_cost", "inv_gen_total", "inv_bat_total", "load_shedding")

# The battery names start with "bat_tech_": they cannot be taken for a
# technology's, whose pattern is matched from the start of the name.
_OBJECTIVE_GROUPS = (
    (re.compile(r"tech_inv_y\d+_t(\d+)_"), "inv_tech_{}"),
    (re.compile(r"bat_tech_pow_inv_y\d+_bt(\d+)_"), "inv_bat_pow_{}"),
    (re.compile(r"bat_tech_cap_inv_y\d+_bt(\d+)_"), "inv_bat_cap_{}"),
    (re.compile(r"trans_inv_y\d+_"), "inv_trans"),
    # Load shed of a bus (VOLL) and its sectors' share (VOLL x criticality
    # premium): every one a multiple of the value of lost load
    (re.compile(r"op_y\d+_d\d+_(?:ll|lol)_"), "op_load_shedding"),
)

_RHS_GROUPS = (
    (re.compile(r"budget_y\d+$"), "cost_budget"),
    (re.compile(r"co2_budget(?:_s\d+)?_y\d+_"), "co2_budget"),
)

# Variables an indicator adds up. A battery technology counts by its power
# (MW), as in the config mode; its energy is not added.
_KPI_VARIABLES = {
    "inv_gen_total": re.compile(r"tech_inv_y\d+_t\d+_"),
    "inv_bat_total": re.compile(r"bat_tech_pow_inv_y\d+_bt\d+_"),
    "load_shedding": re.compile(r"op_y\d+_d\d+_ll_"),
}


def _group_of(name: str, patterns) -> str | None:
    for pattern, group in patterns:
        found = pattern.match(name)
        if found:
            return group.format(*found.groups())
    return None


class LPModel:
    """An LP file held by HiGHS, with the groups of the master that can be
    perturbed in it."""

    def __init__(self, filepath: str | Path):
        path = Path(filepath)
        if not path.is_file():
            raise FileNotFoundError(f"LP file not found: {path}")
        self._highs = highspy.Highs()
        self._highs.setOptionValue("output_flag", False)
        status = self._highs.readModel(str(path))
        lp = self._highs.getLp()
        # A text that is no model is read without an error, as an empty one
        if status == highspy.HighsStatus.kError or lp.num_col_ == 0:
            raise ValueError(f"HiGHS could not read a model from {path}")
        self.variable_names: list[str] = list(lp.col_names_)
        self.constraint_names: list[str] = list(lp.row_names_)
        self._cost = np.array(lp.col_cost_, dtype=float)
        self._row_lower = np.array(lp.row_lower_, dtype=float)
        self._row_upper = np.array(lp.row_upper_, dtype=float)

        objective: dict[str, list[int]] = {}
        kpi: dict[str, list[int]] = {name: [] for name in _KPI_VARIABLES}
        for col, name in enumerate(self.variable_names):
            # A variable without a cost has nothing to multiply
            group = _group_of(name, _OBJECTIVE_GROUPS) if self._cost[col] != 0.0 else None
            if group:
                objective.setdefault(group, []).append(col)
            for kpi_name, pattern in _KPI_VARIABLES.items():
                if pattern.match(name):
                    kpi[kpi_name].append(col)
        rhs: dict[str, list[int]] = {}
        for row, name in enumerate(self.constraint_names):
            finite = np.isfinite(self._row_lower[row]) or np.isfinite(self._row_upper[row])
            group = _group_of(name, _RHS_GROUPS) if finite else None
            if group:
                rhs.setdefault(group, []).append(row)

        self._objective_groups = {g: np.array(c, dtype=np.int32) for g, c in objective.items()}
        self._rhs_groups = {g: np.array(r, dtype=np.int32) for g, r in rhs.items()}
        self._kpi_columns = {k: np.array(c, dtype=np.int64) for k, c in kpi.items()}
        # Multipliers the model held by HiGHS carries now
        self._applied_objective: dict[str, float] = {}
        self._applied_rhs: dict[str, float] = {}

    @property
    def n_vars(self) -> int:
        return len(self.variable_names)

    @property
    def n_constraints(self) -> int:
        return len(self.constraint_names)

    def objective_groups(self) -> dict[str, list[int]]:
        """Group name -> the variables (positions) whose cost it multiplies."""
        return {group: cols.tolist() for group, cols in self._objective_groups.items()}

    def rhs_groups(self) -> dict[str, list[int]]:
        """Group name -> the rows (positions) whose limit it multiplies."""
        return {group: rows.tolist() for group, rows in self._rhs_groups.items()}

    def solve(
        self,
        obj_multipliers: dict[str, float] | None = None,
        rhs_multipliers: dict[str, float] | None = None,
    ) -> dict[str, float]:
        """Solve the model with each group's costs or limits multiplied (a
        group not given keeps the file's values) and return its indicators
        (``LP_KPI_NAMES``). Without an optimal solution the cost is infinite
        and the other indicators are NaN.

        HiGHS starts each solve from the previous one's solution.
        """
        self._set_multipliers(obj_multipliers or {}, rhs_multipliers or {})
        self._highs.run()
        if self._highs.getModelStatus() != highspy.HighsModelStatus.kOptimal:
            return {name: float("inf") if name == "total_cost" else float("nan")
                    for name in LP_KPI_NAMES}
        values = np.asarray(self._highs.getSolution().col_value, dtype=float)
        kpis = {"total_cost": float(self._highs.getInfo().objective_function_value)}
        for name, cols in self._kpi_columns.items():
            kpis[name] = float(values[cols].sum())
        return kpis

    def _set_multipliers(self, objective: dict[str, float], rhs: dict[str, float]) -> None:
        for given, groups in ((objective, self._objective_groups), (rhs, self._rhs_groups)):
            unknown = sorted(set(given) - set(groups))
            if unknown:
                raise ValueError(
                    f"The LP file has no group {', '.join(unknown)}; "
                    f"it has {', '.join(sorted(groups)) or 'none'}")
        for group, cols in self._objective_groups.items():
            factor = float(objective.get(group, 1.0))
            if factor != self._applied_objective.get(group, 1.0):
                self._highs.changeColsCost(len(cols), cols, self._cost[cols] * factor)
                self._applied_objective[group] = factor
        for group, rows in self._rhs_groups.items():
            factor = float(rhs.get(group, 1.0))
            if factor != self._applied_rhs.get(group, 1.0):
                for row in rows:
                    lower, upper = self._row_lower[row], self._row_upper[row]
                    # An infinite side stays as it is
                    self._highs.changeRowBounds(
                        int(row),
                        lower * factor if np.isfinite(lower) else lower,
                        upper * factor if np.isfinite(upper) else upper)
                self._applied_rhs[group] = factor


def read_lp_file(filepath: str | Path) -> LPModel:
    """Read an LP file with HiGHS."""
    return LPModel(filepath)
