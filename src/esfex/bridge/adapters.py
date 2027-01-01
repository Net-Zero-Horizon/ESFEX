"""
Adapter classes for Python↔Julia optimization models.

Provides facade classes that present a Python interface while
delegating to Julia implementations.
"""

import logging
import re
from typing import TYPE_CHECKING, Any, Dict, List, NamedTuple, Optional, Sequence, Tuple, Union

import numpy as np

from esfex.utils.temporal import HOURS_STD_YEAR, aggregate_to_resolution
from esfex.utils.per_unit import system_s_base
from esfex.config.schema import (
    BatteryConfig,
    GeneratorConfig,
    N1SecurityConfig,
    NodeConfig,
    ESFEXConfig,
    SolverConfig,
    SystemConfig,
    TemporalConfig,
    fuel_price_factor,
)
from esfex.config.solver import linear_solver

if TYPE_CHECKING:
    from esfex.topology import ReductionMap, ResultExpander
from esfex.bridge.converters import (
    build_bat_cost_curves_dict,
    build_gen_cost_curves_dict,
    build_outage_mask_by_id,
    build_outage_mask_matrix,
    compile_outage_factor,
    unit_outage_factors,
    absolute_start_hour,
    battery_availability_key,
    battery_technology_availability_key,
    fuel_source_outage_windows,
    outage_window_spans,
    outage_window_tuple,
    StaticConversions,
    battery_static,
    battery_with_availability,
    generator_static,
    generator_with_profiles,
    convert_battery_config,
    convert_battery_technology_config,
    convert_generator_config,
    convert_network_config,
    convert_power_system_result,
    convert_technology_config,
    convert_temporal_config,
    converter_ends,
    expand_node_to_bus_array,
    expand_node_to_bus_matrix,
    py_to_julia_array3,
    py_to_julia_matrix,
    py_to_julia_vector,
    py_to_julia_int_vector,
)
from esfex.bridge.julia_setup import (
    get_esfex_module,
    get_julia,
    jl_once,
    load_solver_package,
)
from esfex.io.demand import load_availability_profile, load_inflow_profile
from esfex.utils.fuel_infrastructure import fuel_infrastructure_by_fuel
from esfex.utils.profiles import columnwise


logger = logging.getLogger(__name__)


# Warnings that would repeat for every rolling window (and every master
# solve) are logged once per run: the runner calls reset_run_warnings() when
# a run starts.
_RUN_WARNINGS: set = set()


def reset_run_warnings() -> None:
    """Forget the warnings logged so far, so a new run logs them again."""
    _RUN_WARNINGS.clear()


def _warn_once(key, msg: str, *args) -> None:
    """``logger.warning(msg, *args)`` the first time ``key`` is seen in a run."""
    if key in _RUN_WARNINGS:
        return
    _RUN_WARNINGS.add(key)
    logger.warning(msg, *args)


# Options of earlier ESFEX versions that the solver no longer has: a Studio
# project saved with one must still run
_RETIRED_SOLVER_OPTIONS = {"highs": frozenset({"pdlp_scaling"})}


def _solver_option_labels(catalog: list[dict]) -> tuple[dict, dict, dict]:
    """``(key → attr, key → default label, key → {str(value): label})`` of a
    solver's option catalog: the GUI saves a combo under its attr with the
    integer value (Gurobi ``Method: 2``), the gates name its labels."""
    key_to_attr: dict[str, str] = {}
    ctrl_default: dict[str, str] = {}
    value_label: dict[str, dict[str, str]] = {}
    for opt in catalog:
        key, attr = opt.get("key"), opt.get("attr", opt.get("key"))
        if key and attr and key != attr:
            key_to_attr[key] = attr
        if key:
            ctrl_default[key] = str(opt.get("default", "choose"))
            if opt.get("values") is not None and opt.get("choices") is not None:
                value_label[key] = {str(v): str(c) for v, c in
                                    zip(opt["values"], opt["choices"])}
    return key_to_attr, ctrl_default, value_label


def _active_method(options: dict, ctrl_key: str, catalog: list[dict]) -> str:
    """Label of the controlling combo ``ctrl_key`` in ``options`` (saved
    under its key or attr, as a label or as its integer value), or its
    default."""
    key_to_attr, ctrl_default, value_label = _solver_option_labels(catalog)
    ctrl_attr = key_to_attr.get(ctrl_key, ctrl_key)
    for kk in (ctrl_key, ctrl_attr):
        if kk in options and options[kk] is not None:
            val = str(options[kk])
            return value_label.get(ctrl_key, {}).get(val, val)
    return ctrl_default.get(ctrl_key, "choose")


def _method_gated_drops(options: dict, solver_name: str = "highs") -> set[str]:
    """Identifiers of solver options to drop because they are method-specific
    and the controlling combo selects a method they do not apply to.

    Some options only apply to some LP algorithms, those their
    ``enabled_when`` lists. An option is dropped when the method selected is
    one it does not list (HiGHS ``simplex_strategy`` with ``ipm``, Gurobi
    ``Crossover`` with primal simplex). It is kept under the automatic method
    when its gate lists it: the solver may run that algorithm (HiGHS's
    ``choose`` solves the dispatch with the simplex, Gurobi's ``Method`` -1
    runs barrier beside it) and accepts the options of the others.

    The controller may be saved as its label (``"barrier"``) or, as the
    Studio writes it, as its integer value (``Method: 2``).

    Pure (no Julia) so it can be unit-tested directly.
    """
    active = solver_name.lower()
    drops: set[str] = set()
    try:
        from esfex.config.solver import SOLVER_OPTIONS
    except Exception:
        return drops

    catalog = SOLVER_OPTIONS.get(active, [])

    for opt in catalog:
        gate = opt.get("enabled_when")
        if not gate:
            continue
        applies = True
        for ctrl_key, allowed in gate.items():
            allowed_set = {str(a) for a in allowed}
            if _active_method(options, ctrl_key, catalog) not in allowed_set:
                applies = False
                break
        if not applies:
            idents = [i for i in (opt.get("attr"), opt.get("key")) if i]
            # Only mark for dropping if the option is actually present in the
            # supplied config, so the result is exactly "what to strip here".
            if any(i in options for i in idents):
                drops.update(idents)
    return drops


def _barrier_options_under_auto_method(options: dict, solver_name: str) -> bool:
    """True when Gurobi's ``Method`` is automatic and ``Crossover`` is off.

    Turning crossover off asks for a barrier solve, but on an LP the
    automatic method runs the concurrent optimizer: barrier shares the
    threads with simplex and the setting only matters if barrier finishes
    first. The caller logs a recommendation to select barrier.
    """
    if solver_name.lower() != "gurobi":
        return False
    try:
        from esfex.config.solver import SOLVER_OPTIONS
    except Exception:
        return False
    catalog = SOLVER_OPTIONS.get("gurobi", [])
    if "Crossover" not in options and "crossover" not in options:
        return False
    return (_active_method(options, "method", catalog) == "auto"
            and _active_method(options, "crossover", catalog) == "off")


# Termination statuses of a solver stopped by a resource limit
_LIMIT_STATUSES = ("TIME_LIMIT", "NODE_LIMIT", "ITERATION_LIMIT",
                   "SOLUTION_LIMIT", "OBJECTIVE_LIMIT", "OTHER_LIMIT",
                   "MEMORY_LIMIT")


def _is_limit_status(status_str: str) -> bool:
    return any(lim in status_str for lim in _LIMIT_STATUSES)


def _accept_limit_incumbent(jl, model, status_str: str,
                            primal_status: str, what: str, advice: str) -> bool:
    """Accept the FEASIBLE point a solver holds when it stopped at a limit.

    True when ``status_str`` is a resource limit (time, nodes, iterations…)
    and the primal status is ``FEASIBLE_POINT`` (not ``INFEASIBLE_POINT``):
    the point is a valid plan or dispatch, only not proven optimal. Logs a
    WARNING with the objective, the solver's bound and the gap when the
    solver gives them, then ``advice``. ``model`` is the JuMP model, passed
    to Julia as an argument: the bridge keeps no model in a global of
    Julia's ``Main``, where it would stay alive, its solver's memory
    included, after its adapter is gone.
    """
    if primal_status.split(".")[-1] != "FEASIBLE_POINT" or not _is_limit_status(status_str):
        return False
    try:
        obj = float(jl_once(jl, "objective_value")(model))
        bound = float(jl_once(jl, "objective_bound")(model))
        if not np.isfinite(bound):
            raise ValueError("no bound")
        gap = abs(obj - bound) / (abs(obj) + 1e-9)
        logger.warning(
            "%s stopped at %s with a FEASIBLE point — accepting it "
            "(objective=%.6g, bound=%.6g, gap=%.2f%%). It is valid but not "
            "proven optimal; %s",
            what, status_str, obj, bound, gap * 100.0, advice,
        )
    except Exception:
        logger.warning(
            "%s stopped at %s with a FEASIBLE point — accepting it "
            "(optimality gap unknown). It is valid but not proven optimal; %s",
            what, status_str, advice,
        )
    return True


def line_loss_totals(jl_model) -> Optional[dict]:
    """What the lines of a solved Julia model lose (``ESFEX.line_loss_totals``),
    summed over lines and steps: ``lost`` (MW·step), ``of_flows`` (what the
    loss model's curve gives for their flows: r·F², or the linear model's
    fraction) and ``solves`` (the model's solves). ``None`` for a model
    without losses or a solution, or on any bridge error."""
    try:
        totals = get_esfex_module().line_loss_totals(jl_model)
        if totals is None:
            return None
        out = {str(k): float(v) for k, v in totals.items()}
    except Exception as exc:  # diagnostics only: never fail a solve on them
        logger.debug(f"No line-loss totals: {exc}")
        return None
    out["solves"] = int(out["solves"])
    return out


def _nodes_without_load_bus(buses, num_nodes: int) -> list[int]:
    """Nodes (0-indexed) whose demand no bus of the dispatch carries.

    The dispatch puts a node's demand on its ``load`` and ``mixed`` buses,
    each taking its ``demand_fraction``; a node with no such bus (no bus at
    all, or only ``connection`` buses) has its demand in no power balance.
    """
    carried = np.zeros(num_nodes)
    for b in buses:
        if getattr(b, "role", "load") in ("load", "mixed") and 0 <= b.parent_node < num_nodes:
            carried[b.parent_node] += max(float(b.demand_fraction), 0.0)
    return [n for n in range(num_nodes) if carried[n] <= 1e-9]


# The LP method of a HiGHS monolithic master whose configuration sets none:
# interior point without crossover, the way PyPSA-Eur (`highs-default`) and
# GenX solve their expansion LP. HiGHS's own choice for an LP is the dual
# simplex, which on one master of one year per node, or of five years with
# 12 investment zones, finds no feasible point in an hour; the interior point
# solves them in 152 s and 354 s (and the year with 12 zones in 21 s against
# 87-105 s). Crossover goes with the method: it takes longer than the
# interior point itself (48 s against 21 s; 413 s against 152 s).
# The Newton system is the augmented one, on which HiGHS's interior point is
# built (Zanetti and Gondzio, 2025) and which it chose by itself on those
# masters (same iterations and objective when asked for). Left to choose on
# a 26-year master of 10 million columns, HiGHS 1.16.0 took the normal
# equations and stopped after 290 s with "cannot create std::vector larger
# than max_size()".
HIGHS_MASTER_METHOD = {"solver": "ipm", "hipo_system": "augmented", "run_crossover": "off"}

# What solves that master when the interior point does not decide it, as
# HiPO or as IPX alone (the retry of every HiGHS master): HiGHS's simplex
# (the dual simplex, its default strategy). It is the rule of HiGHS's
# own solver selection for a method the user did not ask for
# (`solveLpWithSelection`, HiGHS 1.16.1: "The user didn't ask for IPM, so its
# failure must not end the solve"). The interior point without crossover
# stops short on small masters whose costs span many orders of magnitude:
# 3 of the 249 master solves of the Julia test suite end OTHER_ERROR under
# it; IPX alone solves two of them and the dual simplex the third.
HIGHS_MASTER_FALLBACK = {"solver": "simplex"}

# The same for Gurobi: its barrier, without crossover. Gurobi's own choice for
# an LP is the concurrent optimizer: barrier and the simplex share the
# threads, and when barrier ends first its crossover follows. On a 26-year
# master of 2.7 million columns barrier alone ends in 193 s; under Gurobi's
# choice barrier ended at 210 s and the crossover and the simplex after it had
# not ended at 2,005 s. A whole master solve of 10 years: 89 s against 280 s.
GUROBI_MASTER_METHOD = {"Method": 2, "Crossover": 0}

# What solves that master when neither the barrier nor its homogeneous
# algorithm (the retry of every Gurobi master) decides it: Gurobi's own
# choice, with crossover.
GUROBI_MASTER_FALLBACK = {"Method": -1, "Crossover": -1}


class _MasterMethod(NamedTuple):
    attr: str                 # the solver's option that sets the LP method
    unset: tuple[str, ...]    # its values that leave the choice to the solver
    method: dict
    fallback: dict


_MASTER_METHODS = {
    "highs": _MasterMethod("solver", ("", "choose", "none"),
                           HIGHS_MASTER_METHOD, HIGHS_MASTER_FALLBACK),
    "gurobi": _MasterMethod("Method", ("", "auto", "-1", "none"),
                            GUROBI_MASTER_METHOD, GUROBI_MASTER_FALLBACK),
}


def _option_attrs(solver_name: str) -> dict[str, str]:
    """Each known option of *solver_name*, by its Studio key and by the
    solver's own name, to the solver's own name."""
    attr_of: dict[str, str] = {}
    try:
        from esfex.config.solver import SOLVER_OPTIONS
        for opt in SOLVER_OPTIONS.get(solver_name, []):
            attr = opt.get("attr", opt.get("key"))
            for ident in (opt.get("key"), attr):
                if ident:
                    attr_of[ident] = attr
    except Exception:
        pass
    return attr_of


def _master_solver(esfex_config: Any) -> Any:
    """The configured solver as the master takes it. The master is a linear
    program whatever ``power_flow_mode`` the dispatch has: with a solver only
    an AC formulation takes (Ipopt, Clarabel, SCS), HiGHS solves it
    (:func:`~esfex.config.solver.linear_solver`)."""
    solver = getattr(esfex_config, "solver", None)
    return linear_solver(solver) if isinstance(solver, SolverConfig) else solver


def master_default_method(esfex_config: Any, method: Optional[str] = None) -> dict:
    """:data:`HIGHS_MASTER_METHOD` or :data:`GUROBI_MASTER_METHOD` when it
    applies, else ``{}``: the solver is HiGHS or Gurobi, the master is
    monolithic (Benders keeps the solver's own choice for its master and
    subproblems) and neither ``solver.options`` nor
    ``master_problem.solver_options`` sets an LP method, by the solver's name
    or the Studio's (HiGHS's ``choose`` and Gurobi's ``auto`` set none). A
    configuration with no solver section is HiGHS.

    ``method`` is the method the master is solved with when it is not the
    configuration's ``master_problem.solver_method``: a run that asked for
    Benders and solves the monolithic master (TSAM, MGA…) takes the
    monolithic master's method."""
    solver = _master_solver(esfex_config)
    name = str(getattr(solver, "name", "highs")).lower()
    if name not in _MASTER_METHODS:
        return {}
    mp = getattr(esfex_config, "master_problem", None)
    if (method or getattr(mp, "solver_method", "monolithic")) == "benders":
        return {}
    defaults = _MASTER_METHODS[name]
    attr_of = _option_attrs(name)
    for options in (getattr(solver, "options", None), getattr(mp, "solver_options", None)):
        for key, value in (options or {}).items():
            if (attr_of.get(str(key), str(key)) == defaults.attr
                    and str(value).strip().lower() not in defaults.unset):
                return {}
    return dict(defaults.method)


def master_method_fallback(esfex_config: Any, method: Optional[str] = None) -> dict:
    """:data:`HIGHS_MASTER_FALLBACK` or :data:`GUROBI_MASTER_FALLBACK` when
    the master's LP method is ESFEX's own (:func:`master_default_method`),
    else ``{}``: a method written in the configuration is the user's choice,
    and the status of its solve stands."""
    if not master_default_method(esfex_config, method):
        return {}
    name = str(getattr(_master_solver(esfex_config), "name", "highs")).lower()
    return dict(_MASTER_METHODS[name].fallback)


def master_solver_options(esfex_config: Any, method: Optional[str] = None) -> dict:
    """The solver options of every master solve: ``solver.options``, over
    them the master's own LP method when the configuration sets none
    (:func:`master_default_method`), and ``master_problem.solver_options``
    over both.

    A key replaces the same option of the layer below however it is written
    there (the Studio key ``method`` or the solver's ``Method``). The method
    and its crossover come together: with no method set, a crossover of
    ``solver.options`` (the Studio writes the solver's own in every project)
    gives way to the master's, and one in ``master_problem.solver_options``
    stands. A ``hipo_system`` written in either stands.
    """
    solver = _master_solver(esfex_config)
    mp = getattr(esfex_config, "master_problem", None)
    name = str(getattr(solver, "name", "highs")).lower()
    attr_of = _option_attrs(name)

    def over(base: dict, top: dict) -> dict:
        replaced = {attr_of.get(str(k), str(k)) for k in top}
        merged = {k: v for k, v in base.items()
                  if attr_of.get(str(k), str(k)) not in replaced}
        merged.update(top)
        return merged

    layers = [dict(getattr(solver, "options", None) or {}),
              master_default_method(esfex_config, method),
              dict(getattr(mp, "solver_options", None) or {})]
    if layers[1]:
        # No layer sets a method: a ``choose`` or an ``auto`` above must not
        # undo the master's
        layers[2] = {k: v for k, v in layers[2].items()
                     if attr_of.get(str(k), str(k)) != _MASTER_METHODS[name].attr}
        # The Studio does not write the Newton system: one in solver.options
        # is the user's
        if "hipo_system" in layers[0]:
            layers[1].pop("hipo_system", None)
    return over(over(layers[0], layers[1]), layers[2])


def _solver_options_to_julia(options: dict, solver_name: str = "highs") -> Any:
    """Convert Python solver options dict to Julia Dict{String, Any}.

    Repairs saved configurations in two ways:

    1. **Key remapping**: Older GUI builds saved options under their internal
       ``key`` (e.g. ``solver_method``) instead of the real solver attribute
       (``attr``, e.g. ``solver``). HiGHS rejects unknown keys.
    2. **Value normalization**: Combo options with a ``values`` array map
       label strings to integers (e.g. ``simplex_scale_strategy: "choose"``
       → ``1``). HiGHS rejects strings for those options, so a name that is
       not one of the option's raises ``ValueError`` with the valid ones.

    Both lookups are per-solver via SOLVER_OPTIONS metadata, because the
    same name can mean different things across solvers.
    """
    jl = get_julia()
    if not options:
        return jl_once(jl, "Dict{String, Any}")()

    # Build per-solver maps: key → attr remap, and per-attr value normalization.
    # Also build a cross-solver index so we can drop options whose attr clearly
    # belongs to a different solver (e.g. Gurobi's "FeasibilityTol" leaking
    # into a HiGHS run would crash at set_optimizer time).
    active = solver_name.lower()
    key_to_attr: dict[str, str] = {}
    value_map: dict[str, dict[str, Any]] = {}
    known_attrs_active: set[str] = set()
    attr_owners: dict[str, set[str]] = {}  # attr/key → set of solvers that declare it
    try:
        from esfex.config.solver import SOLVER_OPTIONS
        for sname, sopts in SOLVER_OPTIONS.items():
            for opt in sopts:
                key = opt.get("key")
                attr = opt.get("attr", key)
                for ident in (key, attr):
                    if ident:
                        attr_owners.setdefault(ident, set()).add(sname)
                if sname == active:
                    if key and attr and key != attr:
                        key_to_attr[key] = attr
                    if attr:
                        known_attrs_active.add(attr)
                    if key:
                        known_attrs_active.add(key)
                    values = opt.get("values")
                    choices = opt.get("choices")
                    if values is not None and choices is not None and attr:
                        value_map[attr] = dict(zip(choices, values))
                        if key and key != attr:
                            value_map[key] = value_map[attr]
    except Exception:
        pass

    # Options of an LP method other than the selected one — see
    # _method_gated_drops
    method_drops = _method_gated_drops(options, active)
    if _barrier_options_under_auto_method(options, active):
        _warn_once(
            ("solver_option_concurrent", active),
            "Gurobi Method is automatic with Crossover off: on an LP Gurobi runs "
            "its concurrent optimizer, where barrier shares the threads with "
            "simplex and Crossover only applies if barrier finishes first. To "
            "solve every LP by barrier, select method: barrier (Method 2); the "
            "monolithic master already is.",
        )

    jl_dict = jl_once(jl, "Dict{String, Any}")()
    for k, v in options.items():
        key_str = str(k)
        # Remap legacy GUI key → real solver attribute
        attr_str = key_to_attr.get(key_str, key_str)
        if key_str in _RETIRED_SOLVER_OPTIONS.get(active, ()):
            _warn_once(
                ("solver_option_retired", active, key_str),
                "Dropping solver option %r: %s no longer has it.",
                key_str, solver_name,
            )
            continue
        if key_str in method_drops or attr_str in method_drops:
            _warn_once(
                ("solver_option_method", active, key_str),
                "Dropping solver option %r: it does not apply to the LP/QP "
                "method selected.",
                key_str,
            )
            continue
        # Drop options whose attr belongs exclusively to a different solver.
        # Unknown attrs (not in any solver catalog) pass through — they may be
        # valid solver parameters that simply aren't surfaced in the GUI.
        owners = attr_owners.get(attr_str) or attr_owners.get(key_str)
        if owners and active not in owners:
            _warn_once(
                ("solver_option_owner", active, key_str),
                "Dropping solver option %r: attribute belongs to %s, "
                "active solver is %r",
                key_str, "/".join(sorted(owners)), active,
            )
            continue
        # Repair label-as-string for combo-with-integer-values
        if attr_str in value_map and isinstance(v, str):
            if v not in value_map[attr_str]:
                raise ValueError(
                    f"Solver option {key_str!r}: unknown value {v!r}; "
                    f"one of {', '.join(map(str, value_map[attr_str]))}")
            v = value_map[attr_str][v]
        jl_once(jl, "setindex!")(jl_dict, v, attr_str)
    return jl_dict


# Custom-constraint variable axes that are referenced by NAME rather than a raw
# 1-based index. Maps variable → {axis position: ("kind", name→index map)}.
def _operational_axes(system_config):
    gen_idx = {k: i for i, k in enumerate(system_config.generators.keys(), 1)}
    bat_idx = {k: i for i, k in enumerate((system_config.batteries or {}).keys(), 1)}
    return {
        "gen_output": {0: ("generator", gen_idx)},
        "bat_charge": {0: ("battery", bat_idx)},
        "bat_discharge": {0: ("battery", bat_idx)},
        "bat_soc": {0: ("battery", bat_idx)},
    }


def _investment_axes(tech_idx, bat_tech_idx, year_idx):
    # Investment vars index [year, technology, node]; year by value, tech by name.
    yr = ("year", year_idx)
    bat_tech = ("battery technology", bat_tech_idx)
    return {
        "tech_investment": {0: yr, 1: ("technology", tech_idx)},
        "bat_tech_power_investment": {0: yr, 1: bat_tech},
        "bat_tech_capacity_investment": {0: yr, 1: bat_tech},
        "transfer_investment": {0: yr},
    }


def _lookup_axis_entry(kind, m, entry):
    """1-based index of ``entry`` on a named axis, or None if unknown.

    Names match as strings, so a YAML ``1`` finds the key ``"1"`` and
    ``"2030"`` finds the year 2030. On a unit or technology axis an integer
    that names no key is a 1-based position, like on the numeric axes.
    """
    for key in (entry, str(entry)):
        if key in m:
            return m[key]
    if kind == "year":
        try:
            return m.get(int(entry))
        except (TypeError, ValueError):
            return None
    if isinstance(entry, (int, np.integer)) and not isinstance(entry, bool) \
            and 1 <= int(entry) <= len(m):
        return int(entry)
    return None


def _resolve_one(cc, name_axes) -> dict:
    """Resolve a single constraint into a plain spec with 1-based Julia indices
    (``"all"`` → -1). Raises ValueError on an unknown name."""
    spec = {"name": cc.name, "type": cc.type, "sense": cc.sense,
            "rhs": float(cc.rhs), "target": cc.target}
    if cc.type != "linear":
        spec.update(dict(cc.params or {}))
        return spec
    terms = []
    for t in cc.terms:
        axes = name_axes.get(t.variable, {})
        resolved = []
        for pos, entry in enumerate(t.index):
            if entry == "all" or entry == -1:
                resolved.append(-1)
            elif pos in axes:
                kind, m = axes[pos]
                idx = _lookup_axis_entry(kind, m, entry)
                if idx is None:
                    raise ValueError(
                        f"custom constraint '{cc.name}': unknown {kind} "
                        f"'{entry}' for variable '{t.variable}'"
                    )
                resolved.append(idx)
            else:
                resolved.append(int(entry))
        terms.append({"variable": t.variable, "index": resolved,
                      "coefficient": float(t.coefficient)})
    spec["terms"] = terms
    return spec


def resolve_custom_constraints(system_config) -> list[dict]:
    """Resolve the *operational*-target custom constraints (generator/battery
    names → 1-based Julia indices). Pure Python; raises on unknown names."""
    ccs = getattr(system_config, "custom_constraints", None) or []
    axes = _operational_axes(system_config)
    return [_resolve_one(cc, axes) for cc in ccs
            if getattr(cc, "target", "operational") == "operational"]


def resolve_investment_constraints(
    custom_constraints, tech_idx, bat_tech_idx, year_idx,
) -> list[dict]:
    """Resolve the *investment*-target custom constraints (generation and
    battery technology names → 1-based indices in their own list, year values
    → 1-based year indices)."""
    ccs = custom_constraints or []
    axes = _investment_axes(tech_idx, bat_tech_idx, year_idx)
    return [_resolve_one(cc, axes) for cc in ccs
            if getattr(cc, "target", "operational") == "investment"]


def _custom_constraints_to_julia(specs: list[dict], jl) -> Any:
    """Build a Julia ``Vector{Any}`` of ``Dict{String,Any}`` from resolved specs
    (mirrors the seval/setindex! pattern used for solver options). The ``target``
    routing key is dropped — the Julia hooks don't need it."""
    setindex = jl_once(jl, "setindex!")
    push = jl_once(jl, "push!")
    jl_vec = jl_once(jl, "Vector{Any}")()
    for spec in specs:
        jl_spec = jl_once(jl, "Dict{String, Any}")()
        for k, v in spec.items():
            if k == "target":
                continue
            if k == "terms":
                jl_terms = jl_once(jl, "Vector{Any}")()
                for term in v:
                    jl_term = jl_once(jl, "Dict{String, Any}")()
                    setindex(jl_term, str(term["variable"]), "variable")
                    setindex(jl_term, float(term["coefficient"]), "coefficient")
                    jl_idx = jl_once(jl, "Vector{Int}")()
                    for i in term["index"]:
                        push(jl_idx, int(i))
                    setindex(jl_term, jl_idx, "index")
                    push(jl_terms, jl_term)
                setindex(jl_spec, jl_terms, "terms")
            else:
                setindex(jl_spec, v, k)
        push(jl_vec, jl_spec)
    return jl_vec


# ─── Renewable fuel types (no transport cost adjustment) ───
_RENEWABLE_FUELS = {"Sun", "Wind", "Water", "OTEC", "None"}


def _rated_efficiency(eff, rated=None, default: float = 0.35) -> float:
    """Efficiency at rated power of a unit whose fields are per node: the
    mean over the nodes where it has rated power, weighted by that power (over
    the nodes with an efficiency when no rated power is given).

    The plain mean over every node counted the nodes without the unit, whose
    efficiency is 0: a unit at one of 136 nodes came out 136 times less
    efficient and burnt 136 times the fuel. ``default`` when no node has an
    efficiency.
    """
    if eff is None:
        return default
    if np.isscalar(eff):
        return float(eff) if float(eff) > 1e-6 else default
    eff = [float(e or 0.0) for e in eff]
    rated = [float(r or 0.0) for r in (rated or [])]
    pairs = [(e, rated[i]) for i, e in enumerate(eff)
             if e > 1e-6 and i < len(rated) and rated[i] > 0]
    if pairs:
        return sum(e * r for e, r in pairs) / sum(r for _, r in pairs)
    positive = [e for e in eff if e > 1e-6]
    return sum(positive) / len(positive) if positive else default


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Haversine distance in km between two lat/lng points."""
    import math

    la1, lo1 = math.radians(lat1), math.radians(lng1)
    la2, lo2 = math.radians(lat2), math.radians(lng2)
    dlat, dlng = la2 - la1, lo2 - lo1
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(la1) * math.cos(la2) * math.sin(dlng / 2) ** 2
    )
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _py_nested_list_to_julia_vec_vec(jl: Any, nested: List[List], elem_type: str = "Int") -> Any:
    """Convert Python list[list[int|float]] to Julia Vector{Vector{T}}."""
    outer = jl_once(jl, f"Vector{{Vector{{{elem_type}}}}}")()
    to_julia = py_to_julia_int_vector if elem_type == "Int" else py_to_julia_vector
    for inner in nested:
        jl_once(jl, "push!")(outer, to_julia(list(inner)))
    return outer


def _build_gen_q_limits(sys) -> "Any":
    """Build generator reactive power Q_max limits dict for Julia.

    Returns Julia Dict{Int64, Vector{Float64}} — gen_idx → [Q_max per node].
    Only populated for generators with explicit q_max_mvar specified.
    """
    jl = get_julia()
    result = {}
    for g_idx, (gen_key, gen) in enumerate(sys.generators.items(), start=1):
        q_max = getattr(gen, 'q_max_mvar', [])
        if q_max:
            result[g_idx] = [float(q) for q in q_max]
    limits = jl_once(jl, "Dict{Int64, Vector{Float64}}")()
    for g_idx, values in result.items():
        limits[g_idx] = py_to_julia_vector(values)
    return limits


def _node_data(own_values: Optional[dict]) -> "Any":
    """``SystemConfig.own_values`` as the Julia ``NodeData`` of the models'
    inputs (empty without them: every node takes the input's one value)."""
    jl = get_julia()
    data = get_esfex_module().NodeData()
    setindex = jl_once(jl, "setindex!")
    own_values = own_values or {}
    for name, values in (own_values.get("penalties") or {}).items():
        setindex(data.penalties, py_to_julia_vector(values), jl.Symbol(name))
    for field, by_fuel in (own_values.get("fuels") or {}).items():
        if field == "energy_content":
            continue  # in each generator's MWh per fuel unit
        fuels = jl_once(jl, "Dict{String, Vector{Float64}}")()
        for fuel, values in by_fuel.items():
            setindex(fuels, py_to_julia_vector(values), str(fuel))
        setindex(data.fuels, fuels, jl.Symbol(field))
    return data


def _fuel_price_growth(sys) -> "Any":
    """``price_growth_rate`` of each fuel of the ``fuels`` block that grows,
    as the Julia ``Dict{String, Float64}`` the master input takes."""
    jl = get_julia()
    rates = jl_once(jl, "Dict{String, Float64}")()
    setindex = jl_once(jl, "setindex!")
    for key, fuel in (getattr(sys, "fuels", None) or {}).items():
        if fuel.price_growth_rate:
            setindex(rates, float(fuel.price_growth_rate), str(key))
    return rates


def _build_gen_q_limits_min(sys) -> "Any":
    """Build generator reactive power Q_min limits dict for Julia."""
    jl = get_julia()
    result = {}
    for g_idx, (gen_key, gen) in enumerate(sys.generators.items(), start=1):
        q_min = getattr(gen, 'q_min_mvar', [])
        if q_min:
            result[g_idx] = [float(q) for q in q_min]
    limits = jl_once(jl, "Dict{Int64, Vector{Float64}}")()
    for g_idx, values in result.items():
        limits[g_idx] = py_to_julia_vector(values)
    return limits


# A matrix [unit × bus] as Dict{Int, Dict{Int, Float64}}, every entry in
# (rolling-horizon boundary state)
_UNIT_BUS_DICT = """a -> begin
    outer = Dict{Int, Dict{Int, Float64}}()
    for g in axes(a, 1)
        inner = Dict{Int, Float64}()
        for b in axes(a, 2)
            inner[b] = a[g, b]
        end
        outer[g] = inner
    end
    outer
end"""


def _operating_reserve(system) -> tuple[float, list, list]:
    """What *system* requires of operating reserve: its static default ratio
    and its nodes' static and dynamic requirements (MW). Nothing with its
    ``operating_reserve`` off: the models then have no reserve row."""
    if not getattr(system, "operating_reserve", True):
        return 0.0, [], []
    nodes = system.nodes
    return (float(getattr(system, "reserve_static_default_ratio", 0.15)),
            list(getattr(nodes, "reserve_static", []) or []),
            list(getattr(nodes, "reserve_dynamic", []) or []))


def _build_reserve_requirement_dict(reserve_list) -> "Any":
    """Convert per-node reserve list (Python, 0-indexed) into Julia
    Dict{Int64, Float64} keyed by 1-indexed node id. Drop zeros so the LP
    falls back to default_ratio for those nodes.
    """
    jl = get_julia()
    requirement = jl_once(jl, "Dict{Int64, Float64}")()
    for i, v in enumerate(reserve_list or []):
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f > 0:
            requirement[i + 1] = f
    return requirement


def _build_reserve_duration_dict(system) -> "Any":
    """The nodes' ``reserve_duration`` of *system* (hours for which the
    reserve a battery holds must have stored energy behind it) as a Julia
    Dict{Int64, Float64} keyed by 1-indexed node id. Zeros stay: 0 asks for
    no energy. A node the list does not reach has no entry, and the models
    read 1 hour for it."""
    jl = get_julia()
    duration = jl_once(jl, "Dict{Int64, Float64}")()
    for i, v in enumerate(getattr(system.nodes, "reserve_duration", None) or []):
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        duration[i + 1] = max(f, 0.0)
    return duration


# Per-bus fields of a virtual unit that hold capacity: summed when buses merge
_PER_BUS_CAPACITY_FIELDS = ("rated_power", "MaxChargePower", "MaxDischargePower", "capacity")


def _unit_overrides(data: Optional[Dict[str, Any]], needs: Sequence[str],
                    fields: Sequence[str]) -> Optional[Dict[str, Any]]:
    """The *fields* that a unit's entry of ``units_config`` sets on its
    configuration: None without an entry, or when it sets none of *needs*."""
    if data is None or not any(f in data for f in needs):
        return None
    return {f: data[f] for f in fields if f in data}


def _per_bus_unit_on_model_buses(
    vdata: Dict[str, Any],
    reduction_map: Optional["ReductionMap"],
    original_buses: list,
) -> Dict[str, Any]:
    """Lay a per-bus virtual unit out on a reduced dispatch network's buses.

    Units built from master investments (``_is_per_bus``) carry arrays over
    the system's own buses; with ``network_reduction`` the dispatch is built
    on the reduced network, whose bus ``k`` is original bus
    ``retained_original_indices[k]``, so the arrays are re-indexed (they were
    read as reduced-bus arrays, which put capacity on the wrong buses, even
    at another node). Capacity on an eliminated bus moves to the retained bus
    of the same node with the largest ``demand_fraction``; the other per-bus
    fields take the retained buses' values. Other units pass through.
    """
    rm = reduction_map
    n_orig = len(original_buses)
    rp = vdata.get("rated_power") or vdata.get("capacity") or []
    if (rm is None or not vdata.get("_is_per_bus") or not rm.n_original_buses
            or rm.n_original_buses != n_orig or len(rp) != n_orig):
        return vdata
    retained = list(rm.retained_original_indices)
    reduced_of = {o: r for r, o in enumerate(retained)}
    # Eliminated bus → reduced bus that takes its capacity
    target: Dict[int, Optional[int]] = {}
    for o in range(n_orig):
        if o in reduced_of:
            continue
        node = original_buses[o].parent_node
        same_node = [r for r, ob in enumerate(retained)
                     if original_buses[ob].parent_node == node]
        target[o] = max(same_node, default=None, key=lambda r: float(
            getattr(original_buses[retained[r]], "demand_fraction", 0.0) or 0.0))

    out = dict(vdata)
    for field_name, values in vdata.items():
        if not isinstance(values, list) or len(values) != n_orig:
            continue
        if field_name in _PER_BUS_CAPACITY_FIELDS:
            reduced = [float(values[o]) for o in retained]
            for o, r in target.items():
                v = float(values[o] or 0.0)
                if v == 0.0:
                    continue
                if r is None:
                    logger.warning(
                        "%s: %.3g of %s on eliminated bus %s has no retained bus "
                        "in its node; dropped from the reduced dispatch",
                        vdata.get("name"), v, field_name, original_buses[o].bus_id)
                else:
                    reduced[r] += v
            out[field_name] = reduced
        elif field_name == "num_units":
            # The units of the buses whose capacity a retained bus takes
            units = [0] * len(retained)
            for o in range(n_orig):
                r = reduced_of.get(o, target.get(o))
                if r is not None and float(rp[o] or 0.0) > 0:
                    units[r] += int(values[o])
            out[field_name] = [max(1, u) for u in units]
        else:
            out[field_name] = [values[o] for o in retained]
    return out


def _add_unattached_load_shed(result: Dict[str, Any], demand, nodes, jl_input,
                              keep_steps: Optional[int] = None) -> None:
    """Report the demand of nodes without a load bus as unserved load.

    That demand sits in no power balance (see ``_nodes_without_load_bus``),
    so the model can neither serve nor shed it. It is added to the result as
    ``unattached_load_shed`` [node, step] (MW), to ``load_shed_total`` (MWh)
    and, at the model's loss-of-load penalty, to the load-shedding cost, the
    cost total and the objective (only the committed ``keep_steps`` count
    in the totals, as for the rest of the window).
    """
    if not nodes or demand is None:
        return
    dem = np.asarray(demand, dtype=float)               # [step, node]
    n_steps, n_nodes = dem.shape
    unserved = np.zeros((n_nodes, n_steps))
    for n in nodes:
        if n < n_nodes:
            unserved[n] = np.clip(dem[:, n], 0.0, None)
    result["unattached_load_shed"] = unserved
    kept = n_steps if keep_steps is None or not 0 < int(keep_steps) < n_steps else int(keep_steps)
    tres = max(1.0, float(jl_input.temporal.resolution_hours))
    energy = float(unserved[:, :kept].sum()) * tres
    if energy <= 0:
        return
    cost = energy * float(jl_input.loss_of_load_penalty)
    result["load_shed_total"] = float(result.get("load_shed_total", 0.0)) + energy
    result["objective"] = float(result.get("objective", 0.0)) + cost
    cbd = result.get("cost_breakdown")
    if cbd is not None:
        cbd["load_shedding_cost"] = cbd.get("load_shedding_cost", 0.0) + cost
        cbd["total"] = cbd.get("total", 0.0) + cost


def _expand_powersystem_result(
    result: Dict[str, Any],
    expander: "ResultExpander",
) -> Dict[str, Any]:
    """Expand a reduced-network PowerSystemResult dict to original topology.

    Generation / battery arrays have shape ``(n_unit, n_bus, n_t)`` in the
    Julia result.  Voltage angles / prices have shape ``(n_bus, n_t)``.
    Per-line flow arrays are returned as a list of per-line vectors.

    The expander pads the bus axis to the original bus count and remaps
    the line axis using the stored reduction map.
    """
    import numpy as _np

    rm = expander.rm
    if rm.n_reduced_buses == rm.n_original_buses and rm.n_reduced_lines == rm.n_original_lines:
        return result

    # ── Per-bus (gen/bat) 3-D arrays: bus axis = 1 ──
    for key in (
        "gen_output", "curtailment",
        "gen_status", "gen_startup",
        "bat_charge", "bat_discharge", "bat_soc", "bat_spillage",
        "reservoir_level", "reservoir_spillage", "reservoir_pump",
        "electrolyzer_power", "electrolyzer_h2",
    ):
        arr = result.get(key)
        if arr is None:
            continue
        a = _np.asarray(arr)
        if a.ndim == 3 and a.shape[1] == rm.n_reduced_buses:
            result[key] = expander.expand_bus_array(a, axis=1, copy_from_neighbour=False)

    # ── Per-bus 2-D arrays: bus axis = 0 ──
    for key in ("voltage_angle", "energy_prices"):
        arr = result.get(key)
        if arr is None:
            continue
        a = _np.asarray(arr)
        if a.ndim == 2 and a.shape[0] == rm.n_reduced_buses:
            result[key] = expander.expand_bus_array(
                a, axis=0,
                copy_from_neighbour=True,  # leaves inherit, series interpolates
            )
    # Line losses [bus x hour]: a quantity, kept on the retained buses
    arr = result.get("line_losses")
    if arr is not None:
        a = _np.asarray(arr)
        if a.ndim == 2 and a.shape[0] == rm.n_reduced_buses:
            result["line_losses"] = expander.expand_bus_array(
                a, axis=0, copy_from_neighbour=False)

    # ── Per-line flows ──
    # Julia's ``power_flow_by_line`` concatenates transmission lines +
    # transformers (see ``transmission_dc.jl``).  After Phase 2 reduction
    # the Julia side has 0 transformers, so the reduced output length is
    # ``n_reduced_lines``.  The expander re-emits an array of length
    # ``n_original_lines + n_original_transformers`` matching the
    # pre-reduction ordering.
    pf_by_line = result.get("power_flow_by_line")
    if pf_by_line is not None and len(pf_by_line) == rm.n_reduced_lines:
        stacked = _np.stack([_np.asarray(pf) for pf in pf_by_line], axis=0)
        n_tf = getattr(rm, "n_original_transformers", 0)
        if n_tf > 0:
            expanded = expander.expand_line_plus_transformer_array(stacked, axis=0)
        else:
            expanded = expander.expand_line_array(stacked, axis=0)
        result["power_flow_by_line"] = [expanded[i] for i in range(expanded.shape[0])]

    return result


def _resolve_element_bus_mapping(
    sys_config: "SystemConfig",
) -> tuple[
    Dict[str, Dict[int, int]],
    Dict[str, Dict[int, int]],
]:
    """Resolve per-(unit, node) physical bus placement for existing gens and batteries.

    The operational DC-OPF needs every existing piece of generation/storage
    capacity anchored to its real physical bus so the power-flow equations
    reflect the actual transmission topology.  Aggregated configs
    (e.g. a thermal plant with ``rated_power`` non-zero in 7
    different nodes) represent a fleet of plants distributed across the
    network — each per-node entry must land at the bus that actually
    hosts that piece.

    Resolution sources, in priority order:

    1. ``transmission_lines_geo`` entries with ``from/to_endpoint_type ==
       'generator' | 'battery'``: directly identifies the connected bus.
       Provides a unit-wide bus (one entry per gen, all nodes share it).
    2. Explicit ``bus_index`` field on the unit config (Grid Builder anchor).

    Returns:
        ``(gen_bus_per_node, bat_bus_per_node)`` where each dict maps
        ``unit_key → {node_idx: bus_idx}``.  A unit appears for every
        node where its ``rated_power`` is strictly positive.  Nodes
        without an entry fall through to the node's first (canonical)
        bus in :func:`expand_node_to_bus_array`.
    """
    buses = sys_config.buses or []
    bus_id_to_idx = {b.bus_id: i for i, b in enumerate(buses)}
    bus_to_node = {i: int(b.parent_node) for i, b in enumerate(buses)}
    gen_bus_per_node: Dict[str, Dict[int, int]] = {}
    bat_bus_per_node: Dict[str, Dict[int, int]] = {}

    def _set_for_all_active_nodes(
        unit_key: str,
        rated_power: list,
        bus_idx: int,
        dest: Dict[str, Dict[int, int]],
    ) -> None:
        """Apply ``bus_idx`` to every node where the unit has positive capacity.

        Source 1 (endpoint) and Source 2 (``bus_index`` field) only tell
        us a single bus for the whole unit.  Replicate it across every
        active node so we get a complete per-node mapping.
        """
        sub = dest.setdefault(unit_key, {})
        node_of_bus = bus_to_node.get(int(bus_idx))
        for n, v in enumerate(rated_power or []):
            if v and v > 0:
                # Prefer the bus's own parent_node, but the endpoint
                # data is unit-wide so apply unconditionally; the
                # geographic snap will refine it below for multi-node
                # units where the endpoint placement doesn't match.
                if node_of_bus == n:
                    sub.setdefault(n, int(bus_idx))

    # --- Source 0 (authoritative): per-node physical bus_id from the
    # serializer (`bus_id_per_node`).  Each per-node piece of a (possibly
    # multi-node) unit is anchored at its OWN real bus — no replication,
    # no aggregation.  This is the correct physical placement; the other
    # sources are fallbacks for legacy configs that lack it. ---
    def _apply_bus_id_per_node(units, dest):
        for key, cfg in (units or {}).items():
            mapping = getattr(cfg, 'bus_id_per_node', None)
            if not mapping:
                continue
            sub = dest.setdefault(key, {})
            for nd, bid in mapping.items():
                gi = bus_id_to_idx.get(bid)
                if gi is not None:
                    sub[int(nd)] = gi
    _apply_bus_id_per_node(sys_config.generators, gen_bus_per_node)
    _apply_bus_id_per_node(sys_config.batteries, bat_bus_per_node)

    # --- Source 1: explicit gen/bat ↔ bus endpoints in transmission_lines_geo ---
    for line in (sys_config.transmission_lines_geo or []):
        endpoints = [
            (getattr(line, 'from_endpoint_type', None),
             getattr(line, 'from_endpoint_id', None)),
            (getattr(line, 'to_endpoint_type', None),
             getattr(line, 'to_endpoint_id', None)),
        ]
        for i, (etype, eid) in enumerate(endpoints):
            if etype in ('generator', 'battery') and eid:
                other_type, other_id = endpoints[1 - i]
                if other_type == 'bus' and other_id in bus_id_to_idx:
                    # Strip _n{N} suffix: "unit_8_n0" → "unit_8"
                    element_key = re.sub(r'_n\d+$', '', str(eid))
                    bus_idx = bus_id_to_idx[other_id]
                    if etype == 'generator':
                        gen_cfg = (sys_config.generators or {}).get(element_key)
                        if gen_cfg is not None:
                            _set_for_all_active_nodes(
                                element_key, list(getattr(gen_cfg, 'rated_power', []) or []),
                                bus_idx, gen_bus_per_node,
                            )
                    else:
                        bat_cfg = (sys_config.batteries or {}).get(element_key)
                        if bat_cfg is not None:
                            _set_for_all_active_nodes(
                                element_key, list(getattr(bat_cfg, 'rated_power', []) or []),
                                bus_idx, bat_bus_per_node,
                            )

    # --- Source 2: explicit ``bus_index`` field on the unit config ---
    for key, gen in (sys_config.generators or {}).items():
        bi = getattr(gen, 'bus_index', None)
        if bi is None:
            continue
        bi = int(bi)
        if 0 <= bi < len(buses):
            _set_for_all_active_nodes(
                key, list(getattr(gen, 'rated_power', []) or []),
                bi, gen_bus_per_node,
            )
    for key, bat in (sys_config.batteries or {}).items():
        bi = getattr(bat, 'bus_index', None)
        if bi is None:
            continue
        bi = int(bi)
        if 0 <= bi < len(buses):
            _set_for_all_active_nodes(
                key, list(getattr(bat, 'rated_power', []) or []),
                bi, bat_bus_per_node,
            )

    # Drop empty entries to keep the contract clean.
    gen_bus_per_node = {k: v for k, v in gen_bus_per_node.items() if v}
    bat_bus_per_node = {k: v for k, v in bat_bus_per_node.items() if v}
    return gen_bus_per_node, bat_bus_per_node


# Units already warned about free life extension, so the master of every
# myopic year does not repeat the warning: (system, kind, unit key).
_FREE_EXTENSION_WARNED: set = set()


def life_extension_allowed(sys) -> tuple[list[bool], list[bool]]:
    """Whether the master may keep each existing unit past its lifetime.

    A unit's own ``life_extension`` decides; where it is not set, the
    system's (off by default). A unit that may not be extended retires at
    its ``life_time`` and has no life-extension variable in the master.

    Returns:
        ``(generators, batteries)``: one flag per unit, in config order.
    """
    default = bool(getattr(sys, "life_extension", False))

    def _flags(units):
        own = (getattr(u, "life_extension", None) for u in (units or {}).values())
        return [default if flag is None else bool(flag) for flag in own]

    return (_flags(getattr(sys, "generators", None)),
            _flags(getattr(sys, "batteries", None)))


def life_extension_summary(sys, num_years: int) -> dict:
    """Existing capacity that reaches its lifetime within the master's horizon.

    A unit counts where it has capacity at a node and its age there
    (``initial_age`` + year − 1) reaches its ``life_time`` in one of the
    *num_years* years: as ``extendable`` if the master may keep it
    (``life_extension_allowed``), else as ``retiring``.

    Returns:
        ``{"extendable": {"units", "mw"}, "retiring": {"units", "mw",
        "mw_first_year"}}``: units counted once each, MW as rated
        (generators) or of discharge power (batteries); ``mw_first_year`` is
        the part already past its lifetime in the first year.
    """
    out = {"extendable": {"units": 0, "mw": 0.0},
           "retiring": {"units": 0, "mw": 0.0, "mw_first_year": 0.0}}

    def _at(values, n):
        values = list(values or [0])
        return values[n] if n < len(values) else values[-1]

    kinds = ((getattr(sys, "generators", None) or {}, "rated_power"),
             (getattr(sys, "batteries", None) or {}, "MaxDischargePower"))
    for (units, power_field), flags in zip(kinds, life_extension_allowed(sys)):
        for unit, extendable in zip(units.values(), flags):
            reached = first_year = 0.0
            for n, power in enumerate(getattr(unit, power_field, None) or []):
                age, life = _at(unit.initial_age, n), _at(unit.life_time, n)
                if power > 0 and age + num_years - 1 >= life:
                    reached += float(power)
                    if age >= life:
                        first_year += float(power)
            if reached <= 0:
                continue
            group = out["extendable" if extendable else "retiring"]
            group["units"] += 1
            group["mw"] += reached
            if not extendable:
                group["mw_first_year"] += first_year
    return out


def master_converter_index(converters) -> List[int]:
    """Index of each converter the master models: those whose two ends are
    two buses of its network (``converter_ends``). One with both ends on the
    same bus joins nothing and is left out."""
    return [k for k, c in enumerate(converters or [])
            if converter_ends(c)[0] != converter_ends(c)[1]]


def life_extension_invest_costs(sys) -> tuple[dict, dict]:
    """Investment costs that price the life extension of existing units.

    The master charges a life-extended MW ``invest_cost x
    life_extension_cost_factor`` per year. Existing units often carry an
    ``invest_cost`` of 0 (the Studio default), which made extension free.
    Where a unit's ``invest_cost`` is 0 at a node where it has capacity (the
    other nodes are ignored), the candidate it would be replaced with
    supplies the cost: for a generator, the technology with
    the same fuel and type (the one named by its ``technology`` field
    first, else the first in config order); for a battery, the battery
    technology named by its ``technology`` field, else the first battery
    technology. In a merged multi-system run (keys ``{system}__{key}``) the
    candidate comes from the unit's own system, whose costs sit at the
    unit's own nodes. Without a candidate, or where the candidate's cost is 0
    at a node the unit occupies, the extension stays free and a warning is
    logged once per unit. Units whose life may not be extended
    (``life_extension_allowed``) are left as they are.

    Returns:
        ``(gen_costs, bat_costs)``: per-node ``invest_cost`` lists for the
        generator / battery keys that changed.
    """
    def _fill(own, candidate):
        out = list(own)
        for n, c in enumerate(out):
            if c <= 0 and candidate:
                out[n] = float(candidate[n] if n < len(candidate) else candidate[-1])
        return out

    def _warn(kind, key, nodes=None):
        tag = (getattr(sys, "name", ""), kind, key)
        if tag not in _FREE_EXTENSION_WARNED:
            _FREE_EXTENSION_WARNED.add(tag)
            if nodes:
                logger.warning(
                    "%s %r has invest_cost 0 at node(s) %s and its candidate %s has "
                    "none there either: extending its life there is free in the "
                    "master problem.", kind, key, nodes,
                    "technology" if kind == "Generator" else "battery technology")
                return
            logger.warning(
                "%s %r has invest_cost 0 and no candidate %s to take it "
                "from: extending its life is free in the master problem.",
                kind, key,
                "technology with the same fuel and type" if kind == "Generator"
                else "battery technology")

    def _own_system(key, unit, catalogue):
        """Candidates from the unit's own system and the system's prefix.

        A merged unit has key ``{system}__{key}`` and name ``{system}/...``;
        its system's candidates are keyed ``{system}__...`` and their
        per-node lists are 0 at the other systems' nodes.
        """
        system = key.split("__", 1)[0] if "__" in key else None
        if system is None or not str(getattr(unit, "name", "")).startswith(system + "/"):
            return list(catalogue.items()), ""
        prefix = system + "__"
        return [(k, c) for k, c in catalogue.items() if k.startswith(prefix)], prefix

    def _names(k, cand, prefix):
        """A candidate's key and name, also without the merge prefix."""
        names = {k, cand.name}
        if prefix:
            names |= {k[len(prefix):], str(cand.name).split("/", 1)[-1]}
        return names

    def _still_free(costs, rated):
        return [n for n, p in enumerate(rated) if p > 0 and (n >= len(costs) or costs[n] <= 0)]

    gen_extendable, bat_extendable = life_extension_allowed(sys)

    gen_costs: dict = {}
    techs = getattr(sys, "technologies", None) or {}
    for extendable, (key, gen) in zip(gen_extendable,
                                      (getattr(sys, "generators", None) or {}).items()):
        if not extendable:
            continue
        # Only the nodes where the unit has capacity: elsewhere its 0 cost
        # prices nothing
        if not _still_free(gen.invest_cost, gen.rated_power):
            continue
        candidates, prefix = _own_system(key, gen, techs)
        matches = [(k, t) for k, t in candidates
                   if t.fuel == gen.fuel and t.type == gen.type]
        named = [m for m in matches
                 if getattr(gen, "technology", None) in _names(*m, prefix)]
        if not (named or matches):
            _warn("Generator", key)
            continue
        _, tech = (named or matches)[0]
        own = list(gen.invest_cost) + [0.0] * (len(gen.rated_power) - len(gen.invest_cost))
        filled = _fill(own, tech.invest_cost)
        if filled != own:
            gen_costs[key] = filled
        free = _still_free(filled, gen.rated_power)
        if free:
            _warn("Generator", key, free)

    bat_costs: dict = {}
    btechs = getattr(sys, "battery_technologies", None) or {}
    for extendable, (key, bat) in zip(bat_extendable,
                                      (getattr(sys, "batteries", None) or {}).items()):
        if not extendable:
            continue
        if not _still_free(bat.invest_cost, bat.rated_power):
            continue
        candidates, prefix = _own_system(key, bat, btechs)
        named = [m for m in candidates if bat.technology in _names(*m, prefix)]
        if not (named or candidates):
            _warn("Battery", key)
            continue
        _, btech = (named or candidates)[0]
        own = list(bat.invest_cost) + [0.0] * (len(bat.rated_power) - len(bat.invest_cost))
        filled = _fill(own, btech.invest_cost_power)
        if filled != own:
            bat_costs[key] = filled
        free = _still_free(filled, bat.rated_power)
        if free:
            _warn("Battery", key, free)

    return gen_costs, bat_costs


class TransmissionDCAdapter:
    """
    Python adapter for the Julia TransmissionDC model.

    Provides DC power flow constraints using Kirchhoff formulation.
    """

    def __init__(
        self,
        num_nodes: int,
        nodes_config: NodeConfig,
        fuel_transport_distances: List[List[float]],
        s_base_mva: float = 100.0,
        reactance_per_km: float = 0.4,
        voltage_level_kv: float = 220.0,
        max_angle_diff_deg: float = 30.0,
        transmission_lines_geo=None,
        transformers=None,
        acdc_converters=None,
        freq_converters=None,
        buses=None,
    ):
        """
        Initialize the TransmissionDC adapter.

        Args:
            num_nodes: Number of nodes in the network
            nodes_config: Node configuration
            fuel_transport_distances: Distance matrix (km)
            s_base_mva: System power base (MVA) of the per-unit values
            reactance_per_km: Line reactance (Ohm/km)
            voltage_level_kv: Nominal voltage (kV)
            max_angle_diff_deg: Maximum angle difference (degrees, ACOPF)
            transmission_lines_geo: Per-line transmission data (optional)
            transformers: Transformer definitions (optional)
            acdc_converters: AC/DC converter definitions (optional)
            freq_converters: Frequency converter definitions (optional)
            buses: Bus definitions (optional, auto-creates one per node)
        """
        from esfex.config.schema import DCPowerFlowConfig

        self.num_nodes = num_nodes
        self.nodes_config = nodes_config
        self.distances = fuel_transport_distances

        # Get Julia module
        ESFEX = get_esfex_module()

        # Build a DCPowerFlowConfig from the provided parameters
        dc_config = DCPowerFlowConfig(
            reactance_per_km=reactance_per_km,
            voltage_level_kv=voltage_level_kv,
            max_angle_diff_deg=max_angle_diff_deg,
            slack_bus=0,
        )

        # Create Julia NetworkConfig via the converter
        jl_network = convert_network_config(
            nodes_config, dc_config, fuel_transport_distances,
            transmission_lines_geo=transmission_lines_geo,
            transformers=transformers,
            acdc_converters=acdc_converters,
            freq_converters=freq_converters,
            buses=buses,
            s_base_mva=s_base_mva,
        )

        # Create Julia TransmissionDC instance
        self._jl_transmission = ESFEX.TransmissionDC(jl_network)

        # Cache properties
        self.lines = self._get_lines()
        self.line_reactances = self._get_line_reactances()

    def _get_lines(self) -> List[tuple]:
        """Get the list of transmission lines."""
        jl_lines = self._jl_transmission.lines

        lines = []
        for line in jl_lines:
            # Convert 1-indexed Julia to 0-indexed Python
            lines.append((int(line[0]) - 1, int(line[1]) - 1))

        return lines

    def _get_line_reactances(self) -> Dict[tuple, float]:
        """Get line reactances keyed by (from, to) tuple (0-indexed)."""
        jl_reactances = self._jl_transmission.line_reactances
        jl_lines = self._jl_transmission.lines

        reactances = {}
        for idx in range(len(jl_reactances)):
            line = (int(jl_lines[idx][0]) - 1, int(jl_lines[idx][1]) - 1)
            reactances[line] = float(jl_reactances[idx])

        return reactances

    @property
    def incidence_matrix(self) -> np.ndarray:
        """Get the node-line incidence matrix."""
        return np.array(self._jl_transmission.incidence_matrix)



def _solved_values(self):
    """The Julia ``SolvedValues`` of an adapter's solved model, read from the
    solver once per solve (kept in ``_solution``, which a solve empties);
    None without a solution."""
    if self._solution is None:
        self._solution = jl_once(
            get_julia(), "m -> ESFEX.has_values(m) ? ESFEX.SolvedValues(m) : nothing")(self._jl_model)
    return self._solution


class PowerSystemAdapter:
    """
    Python adapter for the Julia PowerSystem optimization model.

    Provides the same interface as the legacy Python PowerSystem class
    while using the Julia JuMP implementation.
    """

    # Of the model as built and as last solved, once asked for:
    # ((steps, primary energy), CommittedSteps) and SolvedValues
    _committed: Optional[Tuple[Tuple, Any]] = None
    _solution: Any = None
    _solved_values = _solved_values

    def __init__(
        self,
        config: Union[ESFEXConfig, SystemConfig],
        demand: np.ndarray,
        hours: int,
        num_nodes: int,
        year: int,
        base_year: int,
        mode: str = "development",
        availability_cache: Optional[Dict[str, np.ndarray]] = None,
        inflow_cache: Optional[Dict[str, np.ndarray]] = None,
        start_hour: int = 0,
        run_mode: Optional[str] = None,
        **kwargs,
    ):
        """
        Initialize the PowerSystem adapter.

        Args:
            config: ESFEX or System configuration
            demand: Demand array (hours x nodes)
            hours: Number of hours
            num_nodes: Number of nodes
            year: Current simulation year
            base_year: Base year for calculations
            mode: Dispatch formulation ("economic_dispatch" or
                "unit_commitment"; a development run's dispatch is one of them)
            availability_cache: Pre-loaded availability profiles {gen_key: array}
            inflow_cache: Pre-loaded inflow profiles {gen_key: array} for reservoir hydro
            start_hour: Start hour within the year for slicing availability/inflow profiles
            run_mode: The run's ``simulation_mode`` ("development",
                "unit_commitment", "economic_dispatch"), which
                ``n1_security.apply_to_modes`` lists. Defaults to the
                configuration's ``simulation_mode`` (``mode`` without one).
            **kwargs: Additional parameters (system_config: explicit
                SystemConfig override; static_conversions: the
                :class:`~esfex.bridge.converters.StaticConversions` of the
                run, without one nothing is taken from an earlier window)
        """
        # Accept explicit system_config override (used by runner to pass
        # the merged system instead of config.primary_system).
        system_config_override = kwargs.pop("system_config", None)
        # The configuration file: relative profile paths resolve next to it
        self._config_path = kwargs.pop("config_path", None)
        # What the input holds that does not depend on the window: the
        # runner hands every window of a run the same store
        self._static = kwargs.pop("static_conversions", None) or StaticConversions()
        if isinstance(config, ESFEXConfig):
            self.esfex_config = config
            self.system_config = system_config_override or config.primary_system
        else:
            self.esfex_config = None
            self.system_config = system_config_override or config

        self.demand = demand
        self.hours = hours
        self.num_nodes = num_nodes
        self.year = year
        self.base_year = base_year
        self.mode = mode
        if run_mode is None:
            run_mode = self.esfex_config.simulation_mode if self.esfex_config else mode
        self.run_mode = run_mode
        self.availability_cache = availability_cache or {}
        self.inflow_cache = inflow_cache or {}
        self.start_hour = start_hour
        self.units_config = kwargs.get('units_config', {})  # Updated capacities from investments
        self.sectoral_demand = kwargs.get('sectoral_demand', {})  # Sectoral demand arrays
        self.rooftop_generation = kwargs.get('rooftop_generation', None)  # (hours × nodes) or None
        # Year-specific RE target (development mode only). target_re_penetration
        # is a planning target: without a year's value the dispatch applies none.
        # A list holds one target per system of a merged multi-system run.
        self.re_penetration_target_override = kwargs.get('re_penetration_target', None)
        # First and last step (0-based, inclusive) of each stretch the RE
        # target is held over; none: the whole model
        self.re_target_ranges = [(int(a), int(b))
                                 for a, b in (kwargs.get('re_target_ranges') or [])]
        self.boundary_conditions = kwargs.get('boundary_conditions', {}) or {}
        self.kwargs = kwargs

        self._jl_model = None
        self._jl_vars = None
        self._jl_input = None
        self._fallback_model = None  # Set when JuMP optimize! fails but LP fallback succeeds
        self._reduction_map = None  # Set in _create_input when network_reduction.enabled

        logger.debug(f"PowerSystemAdapter initialized: {hours}h, {num_nodes} nodes, mode={mode}")

    def _grown_fuel_cost(self, gen: GeneratorConfig) -> GeneratorConfig:
        """*gen* with its ``fuel_cost`` grown to this window's year at the
        ``price_growth_rate`` of its fuel in the ``fuels`` block, from the
        run's first year (``fuel_price_factor``, as the master charges it).
        A unit whose fuel is not in ``fuels`` keeps its ``fuel_cost``; offer
        curves stay as given."""
        grown = [c * fuel_price_factor(self.system_config.fuels_at(n), gen.fuel,
                                       self.year, self.base_year) if c else c
                 for n, c in enumerate(gen.fuel_cost)]
        return gen if grown == gen.fuel_cost else gen.model_copy(update={"fuel_cost": grown})

    def _fuel_growth_source(self) -> tuple:
        """What :meth:`_grown_fuel_cost` reads besides the unit: the two
        years, and each fuel's ``price_growth_rate`` as the run and each
        system of a merged run set it."""
        def rates(fuels) -> dict:
            return {name: fuel.price_growth_rate for name, fuel in (fuels or {}).items()}

        sysc = self.system_config
        return (self.year, self.base_year, rates(sysc.fuels),
                [(list(merged.nodes), rates(merged.fuels))
                 for merged in getattr(sysc, "merged_systems", None) or []])

    def _slice_availability(self, cached: np.ndarray, resolution_hours: int) -> Optional[np.ndarray]:
        """Slice a cached hourly profile (availability, inflow) to this window.

        ``start_hour`` counts from the start of the model year. The profile is
        indexed by horizon hour (year index × 8760 + hour), wrapping around
        when it is shorter, as in the master problem: a multi-year profile
        gives each year its own block, a one-year profile repeats. A profile
        with one column for every node comes back as one (``columnwise``).
        """
        return columnwise(cached, lambda p: self._window_rows(p, resolution_hours))

    def _window_rows(self, cached: np.ndarray, resolution_hours: int) -> np.ndarray:
        """The rows of this window of ``cached`` (see :meth:`_slice_availability`)."""
        start = absolute_start_hour(self.year, self.base_year, self.start_hour) % max(len(cached), 1)
        if resolution_hours > 1 and len(cached) > self.hours:
            # The steps of the window, each the mean of its own hours: the
            # rows the whole profile has there once averaged, which every
            # window averaged again
            first = start // resolution_hours
            last = max(first, min(first + self.hours, len(cached) // resolution_hours))
            return aggregate_to_resolution(
                cached[first * resolution_hours:last * resolution_hours],
                target_hours=resolution_hours)
        else:
            end_h = start + self.hours
            if end_h <= len(cached):
                return cached[start:end_h]
            elif start < len(cached):
                return np.concatenate([
                    cached[start:],
                    cached[:end_h - len(cached)]
                ])
            else:
                wrapped_start = start % len(cached)
                wrapped_end = wrapped_start + self.hours
                if wrapped_end <= len(cached):
                    return cached[wrapped_start:wrapped_end]
                else:
                    return np.concatenate([
                        cached[wrapped_start:],
                        cached[:wrapped_end - len(cached)]
                    ])

    def _storage_availability(self, cache_key: str, availability_file: Optional[str],
                              num_nodes: int, resolution_hours: int,
                              owner: str) -> Optional[np.ndarray]:
        """This window's availability profile of a battery (``[steps × nodes]``),
        or None when it has none: the runner's preloaded profile
        (``availability_cache[cache_key]``, else by file name), else read
        from ``availability_file``."""
        if not availability_file:
            return None
        cached = self.availability_cache.get(cache_key)
        if cached is None:
            cached = self.availability_cache.get(availability_file)
        if cached is None:
            cached = self._load_availability_file(availability_file, num_nodes, owner)
        return self._slice_availability(cached, resolution_hours)

    def _load_availability_file(self, availability_file: str, num_nodes: int,
                                owner: str) -> np.ndarray:
        """Hourly profile of a unit not in ``availability_cache``.

        Read with the runner's reader (:func:`esfex.io.demand.
        load_run_availability`): path under the configuration's directory
        (``config_path``), Feb 29 dropped by the calendar of ``date_start``.
        Pass the result through :meth:`_slice_availability` like a cached one.
        """
        from pathlib import Path

        from esfex.io.demand import load_run_availability
        from esfex.utils.temporal import parse_date_start

        config_path = getattr(self, "_config_path", None)
        config_dir = Path(config_path).parent if config_path else Path(".")
        date_start = None
        if self.esfex_config is not None:
            date_start = parse_date_start(self.esfex_config.date_start).strftime("%d/%m/%Y %H:%M")
        return load_run_availability(config_dir, availability_file, num_nodes, date_start,
                                     owner=owner)

    def build_model(self, external_model=None):
        """
        Build the JuMP optimization model.

        Args:
            external_model: Optional external model to add constraints to
        """
        ESFEX = get_esfex_module()
        jl = get_julia()

        import time as _time
        logger.debug("Building Julia PowerSystem model...")

        # Cross-check the SystemConfig topology vs what the solver
        # will actually see. Surfaces silent drops & orphan islands
        # before the solve consumes them.
        try:
            from esfex.bridge.topology_audit import audit_system_config
            audit = audit_system_config(self.system_config)
            if not audit.is_clean():
                logger.warning(
                    "Topology audit before solve:\n%s", audit.summary()
                )
                if audit.lines_dropped_unresolved:
                    logger.warning(
                        "  Lines silently dropped (unresolved buses): %s",
                        audit.lines_dropped_unresolved[:20],
                    )
                if audit.orphan_buses:
                    logger.warning(
                        "  Orphan buses (no edges): %s",
                        audit.orphan_buses[:20],
                    )
                if audit.surplus_components:
                    logger.warning(
                        "  Components with generation but no demand: %d "
                        "(generation in these will not reach demand)",
                        len(audit.surplus_components),
                    )
        except Exception:
            logger.debug("topology_audit failed (non-fatal)", exc_info=True)

        # Build PowerSystemInput (Python → Julia data conversion)
        t0 = _time.perf_counter()
        self._jl_input = self._create_input()
        t_input = _time.perf_counter() - t0
        self._committed = self._solution = None

        # Resolve declarative user constraints targeting the operational model.
        op_specs = resolve_custom_constraints(self.system_config)

        # Create model and variables (JuMP model construction)
        t0 = _time.perf_counter()
        if op_specs:
            self._jl_model, self._jl_vars = ESFEX.create_power_system(
                self._jl_input,
                custom_constraints=_custom_constraints_to_julia(op_specs, jl),
            )
        else:
            self._jl_model, self._jl_vars = ESFEX.create_power_system(self._jl_input)
        t_build = _time.perf_counter() - t0

        logger.info(f"⏱ PowerSystem adapter: _create_input={t_input:.2f}s, "
                     f"create_power_system={t_build:.2f}s")

    def _create_input(self) -> Any:
        """Create the Julia PowerSystemInput struct."""
        ESFEX = get_esfex_module()
        jl = get_julia()

        sys = self.system_config
        # Get num_nodes from NodeConfig or calculate from connections matrix
        import math
        num_nodes = sys.nodes.num_nodes or int(math.sqrt(len(sys.nodes.nodes_connections)))
        temporal = self.esfex_config.temporal if self.esfex_config else TemporalConfig()
        resolution_hours = getattr(temporal, 'resolution_hours', 1)

        # ── Optional internal network reduction ──
        # When enabled, the bus-level transmission topology is reduced
        # before model construction.  The reduction is stored on self so
        # post-solve result expansion can recover original-topology values.
        self._reduction_map = None
        if (self.esfex_config is not None
                and getattr(self.esfex_config, "network_reduction", None) is not None
                and self.esfex_config.network_reduction.enabled
                and sys.buses):
            from esfex.topology import reduce_network
            import time as _t
            t0 = _t.perf_counter()
            kron_flag = bool(getattr(
                self.esfex_config.network_reduction, "kron_deg3", False
            ))
            reduced_sys, self._reduction_map = reduce_network(
                sys, kron_deg3=kron_flag,
            )
            t_reduce = _t.perf_counter() - t0
            logger.info(
                f"⏱ Network reduction: {t_reduce:.2f}s — "
                f"{self._reduction_map.summary()}"
            )
            sys = reduced_sys


        # Build bus_to_node mapping for per-node → per-bus expansion.
        # Converter functions expand per-node arrays to per-bus arrays
        # (capacity at the unit's bus, properties replicated) whenever the bus
        # list is not the identity mapping over nodes — see
        # ``node_bus_mapping_required``. A reduced network can have FEWER buses
        # than nodes, which the old ``num_buses > num_nodes`` test missed.
        from esfex.config.schema import BusConfig
        from esfex.bridge.converters import node_bus_mapping_required
        buses = sys.buses or [
            BusConfig(bus_id=f"bus_{i}", parent_node=i, demand_fraction=1.0)
            for i in range(num_nodes)
        ]
        bus_to_node_0idx = [b.parent_node for b in buses]
        num_buses = len(buses)
        # Names of the model's buses (reduced network included), in its order
        self.bus_ids = [str(b.bus_id) for b in buses]
        need_expansion = node_bus_mapping_required(buses, num_nodes)
        b2n_arg = bus_to_node_0idx if need_expansion else None
        self._unattached_nodes = _nodes_without_load_bus(buses, num_nodes)
        _dem = np.asarray(self.demand) if self.demand is not None else None
        _orphan = [n for n in self._unattached_nodes
                   if _dem is not None and _dem.ndim == 2 and n < _dem.shape[1]
                   and float(np.nanmax(_dem[:, n], initial=0.0)) > 0.0]
        if _orphan:
            _warn_once(
                ("unattached_nodes", sys.name, tuple(_orphan)),
                "%d node(s) have no operational load bus (%s%s): their demand "
                "cannot be served and is reported as unserved load (loss of "
                "load, priced at the loss_of_load penalty). Units at a node "
                "with no bus at all are not dispatched. Give each such node a "
                "bus with role 'load' or 'mixed' (a network reduction can "
                "also leave nodes without buses).",
                len(_orphan), _orphan[:10],
                "…" if len(_orphan) > 10 else "",
            )

        # Resolve generator/battery → bus mapping from transmission_lines_geo
        gen_bus_per_node, bat_bus_per_node = _resolve_element_bus_mapping(sys)
        if gen_bus_per_node:
            logger.debug(
                f"Resolved generator (gen,node)→bus mapping: "
                f"{sum(len(v) for v in gen_bus_per_node.values())} entries"
            )
        if bat_bus_per_node:
            logger.debug(
                f"Resolved battery (bat,node)→bus mapping: "
                f"{sum(len(v) for v in bat_bus_per_node.values())} entries"
            )

        # Scheduled interruptions (deterministic outages): index every element's
        # windows once, keyed by type then id. Generators fold their windows into
        # the availability matrix in the loop below; other element categories are
        # compiled into the centralised outage_masks dict passed to Julia.
        # Windows are in absolute horizon hours: locate this window in them.
        outage_hour0 = absolute_start_hour(self.year, self.base_year, self.start_hour)
        outage_by_type: dict[str, dict[str, list]] = {}
        # Generator / battery windows may target one node of the unit.
        outage_nodes: dict[str, dict[str, list]] = {}
        for _ow in getattr(sys, "outage_schedule", None) or []:
            outage_by_type.setdefault(_ow.element_type, {}).setdefault(
                _ow.element_id, []
            ).append(outage_window_tuple(_ow))
            outage_nodes.setdefault(_ow.element_type, {}).setdefault(
                _ow.element_id, []
            ).append(getattr(_ow, "node", None))
        outage_by_gen = outage_by_type.get("generator", {})
        bat_windows_by_key = outage_by_type.get("battery", {})
        for _key, _nodes in outage_nodes.get("battery", {}).items():
            _bat = sys.batteries.get(_key)
            if _bat is not None and any(n is not None for n in _nodes) and \
                    sum(1 for c in _bat.capacity if c > 0) > 1:
                logger.warning(
                    "Outage window on one node of battery %r: battery outages "
                    "apply to the whole unit, which has capacity at several "
                    "nodes.", _key)

        # What the units and the network have that no window changes is
        # converted once and taken from the run's store (StaticConversions)
        static = self._static
        fuel_growth = self._fuel_growth_source()

        # Convert generators with availability profiles
        # Track order for cost curve mapping (key, python_config) in Julia push order
        gen_order = []
        jl_generators = jl_once(jl, "Vector{GeneratorConfig}")()
        for key, gen in sys.generators.items():
            # Use cached availability if available, otherwise load from file
            availability = None
            if key in self.availability_cache:
                # Pre-loaded cache at full resolution: slice this year's window
                # (mean aggregation for resolution > 1, correct for capacity factors)
                availability = self._slice_availability(
                    self.availability_cache[key], resolution_hours
                )
            elif hasattr(gen, 'availability_file') and gen.availability_file:
                # Not preloaded: read it as the runner does and slice this
                # window. A profile that cannot be read is an error: skipping
                # here dropped the whole generator from the dispatch.
                availability = self._slice_availability(
                    self._load_availability_file(
                        gen.availability_file, num_nodes, f"Generator {key!r}"),
                    resolution_hours,
                )

            # Updated capacities from units_config (investments and
            # cumulative capacities from MasterProblem), with the ageing
            # overrides (no degradation and no end of life for MasterProblem
            # cumulative capacities, which already hold the retirements and
            # life extension) and the units left of that capacity
            # (units_in_service)
            updated = _unit_overrides(
                self.units_config.get(key), ('rated_power',),
                ('rated_power', 'degradation_rate', 'initial_age', 'life_time', 'num_units'))
            gen_bus_map = gen_bus_per_node.get(key)

            def build_generator(gen=gen, updated=updated, gen_bus_map=gen_bus_map):
                unit = GeneratorConfig(**{**gen.model_dump(), **updated}) if updated else gen
                unit = self._grown_fuel_cost(unit)
                return unit, generator_static(unit, bus_to_node=b2n_arg, bus_per_node=gen_bus_map)

            gen_to_convert, jl_static = static.get(
                ("generator", key), (gen, updated, fuel_growth, b2n_arg, gen_bus_map),
                build_generator)

            # Reservoir inflow profile
            inflow = None
            if key in self.inflow_cache:
                # Mean aggregation for resolution > 1 (m³/s average over period)
                inflow = self._slice_availability(
                    self.inflow_cache[key], resolution_hours
                )

            # Apply scheduled interruptions as an availability mask. Materialise
            # a ones matrix for dispatchable units (no CF profile) so the outage
            # still bites — Julia now caps every generator by availability.
            gen_windows = outage_by_gen.get(key)
            if gen_windows:
                if availability is None:
                    availability = np.ones((self.hours, num_nodes), dtype=float)
                elif availability.ndim == 1:
                    availability = np.repeat(availability[:, None], num_nodes, axis=1)
                else:
                    availability = availability.copy()
                win_nodes = outage_nodes["generator"][key]
                for node in sorted({n for n in win_nodes if n is not None}) + [None]:
                    windows = [w for w, n in zip(gen_windows, win_nodes) if n == node]
                    if not windows:
                        continue
                    factor = compile_outage_factor(
                        windows, outage_hour0, self.hours, resolution_hours
                    )
                    if node is None:
                        availability = availability * factor[:, None]
                    elif node < availability.shape[1]:
                        availability[:, node] = availability[:, node] * factor

            jl_gen = generator_with_profiles(jl_static, availability, inflow,
                                             len(gen_to_convert.rated_power), b2n_arg, static)
            jl_once(jl, "push!")(jl_generators, jl_gen)
            gen_order.append((key, gen_to_convert))

        # Create virtual generators from investment units in units_config
        # These are created by _build_config_from_cumulative() but don't exist
        # in sys.generators — they represent technology investments from MasterProblem
        per_bus_gen_keys: set = set()
        for key, vdata in self.units_config.items():
            if key in sys.generators:
                continue  # Already handled above
            if vdata.get("_type") == "battery" or vdata.get("type") == "Storage":
                continue  # Batteries handled below
            if "rated_power" not in vdata:
                continue
            vdata = _per_bus_unit_on_model_buses(vdata, self._reduction_map,
                                                 self.system_config.buses or [])
            rp = vdata["rated_power"]
            if not rp or max(rp) < 0.01:
                continue

            nn = len(rp)
            # Per-bus virtual generators: arrays already at bus-level length,
            # no node→bus expansion. The others (master investments) have no
            # fixed physical bus per node: placed at the role-aware preferred
            # bus per node, so the operational LP receives the master's
            # per-node capacity at a sensible bus — no replication / node cap
            # gymnastics that risk LP infeasibility.
            is_per_bus = vdata.get('_is_per_bus', False)
            v_b2n = None if is_per_bus and b2n_arg is not None else b2n_arg

            def build_virtual_generator(key=key, vdata=vdata, nn=nn, v_b2n=v_b2n):
                # A GeneratorConfig from the virtual unit dict
                unit = GeneratorConfig(
                    name=vdata.get("name", key),
                    type=vdata.get("type", "Renewable"),
                    fuel=vdata.get("fuel", "None"),
                    reservable=vdata.get("reservable", False),
                    risk_coefficient=vdata.get("risk_coefficient", [1.0]),
                    rated_power=vdata["rated_power"],
                    min_power=vdata.get("min_power", [0.0] * nn),
                    eff_at_rated=vdata.get("eff_at_rated", [1.0] * nn),
                    eff_at_min=vdata.get("eff_at_min", [1.0] * nn),
                    ramp_up=vdata.get("ramp_up", [1.0] * nn),
                    ramp_down=vdata.get("ramp_down", [1.0] * nn),
                    min_up=vdata.get("min_up", [0] * nn),
                    min_down=vdata.get("min_down", [0] * nn),
                    fuel_cost=vdata.get("fuel_cost", [0.0] * nn),
                    fixed_cost=vdata.get("fixed_cost", [0.0] * nn),
                    maintenance_cost=vdata.get("maintenance_cost", [0.0] * nn),
                    start_up_cost=vdata.get("start_up_cost", [0.0] * nn),
                    inertia=vdata.get("inertia", [0.0] * nn),
                    life_time=vdata.get("life_time", [999] * nn),
                    initial_age=vdata.get("initial_age", [0] * nn),
                    degradation_rate=vdata.get("degradation_rate", [0.0] * nn),
                    decommissioning_cost=vdata.get("decommissioning_cost", [0.0] * nn),
                    # Units of the technology's unit_size (one when it has none)
                    num_units=vdata.get("num_units", [1] * nn),
                    invest_cost=[0.0] * nn,
                    frequency_hz=vdata.get("frequency_hz", 50.0),
                    current_type=vdata.get("current_type", "AC"),
                    availability_file=vdata.get("availability_file") or vdata.get("Availability"),
                    # The technology's bidding curve, so the dispatch prices the
                    # unit as the master did (flat fuel_cost otherwise).
                    fuel_cost_curve=vdata.get("fuel_cost_curve"),
                )
                unit = self._grown_fuel_cost(unit)
                return unit, generator_static(unit, bus_to_node=v_b2n)

            vgen, jl_static = static.get(
                ("virtual generator", key), (vdata, fuel_growth, v_b2n), build_virtual_generator)

            # Load availability profile for virtual generator
            v_avail = None
            avail_file = vdata.get("availability_file") or vdata.get("Availability")
            if avail_file:
                # Try availability cache by file path
                if avail_file in self.availability_cache:
                    v_avail = self._slice_availability(
                        self.availability_cache[avail_file], resolution_hours
                    )
                else:
                    # Try to find by matching availability file across cached generators
                    for cached_key, cached_arr in self.availability_cache.items():
                        cached_gen = sys.generators.get(cached_key)
                        if cached_gen and (
                            getattr(cached_gen, 'availability_file', None) == avail_file
                        ):
                            v_avail = self._slice_availability(cached_arr, resolution_hours)
                            break
                    else:
                        v_avail = self._slice_availability(
                            self._load_availability_file(
                                avail_file, num_nodes, f"Technology unit {key!r}"),
                            resolution_hours,
                        )

            # No availability_file: available at full capacity (normal for a
            # thermal technology; a renewable one is reported once per run
            # when the runner preloads the profiles, not in every window).

            # Per-bus virtual generators: the availability on the buses too
            if is_per_bus and b2n_arg is not None:
                if v_avail is not None and v_avail.shape[1] < num_buses:
                    v_avail_bus = np.zeros((v_avail.shape[0], num_buses))
                    for b_idx in range(num_buses):
                        n_idx = bus_to_node_0idx[b_idx]
                        if n_idx < v_avail.shape[1]:
                            v_avail_bus[:, b_idx] = v_avail[:, n_idx]
                    v_avail = v_avail_bus
            jl_vgen = generator_with_profiles(jl_static, v_avail, None, nn, v_b2n, static)
            jl_once(jl, "push!")(jl_generators, jl_vgen)
            gen_order.append((key, vgen))
            if is_per_bus and b2n_arg is not None:
                per_bus_gen_keys.add(key)
            avail_mean = float(np.mean(v_avail)) if v_avail is not None else 1.0
            logger.debug("Virtual gen: %s, type=%s, rated=%s, availability %s (mean %.3f)",
                         vdata.get('name', key), vdata.get('type'), rp,
                         "profile" if v_avail is not None else "none, full capacity",
                         avail_mean)

        # Convert batteries
        bat_order = []  # (key, python_config) in Julia push order
        jl_batteries = jl_once(jl, "Vector{BatteryConfig}")()
        for key, bat in sys.batteries.items():
            # Updated capacity or power ratings from units_config, with the
            # power, energy and ageing of a battery the master keeps past its
            # lifetime (_apply_master_battery_life)
            updated = _unit_overrides(
                self.units_config.get(key), ('capacity', 'MaxChargePower'),
                ('capacity', 'MaxChargePower', 'MaxDischargePower', 'rated_power',
                 'degradation_rate', 'initial_age', 'life_time'))
            bat_bus_map = bat_bus_per_node.get(key)

            def build_battery(bat=bat, updated=updated, bat_bus_map=bat_bus_map):
                unit = BatteryConfig(**{**bat.model_dump(), **updated}) if updated else bat
                return unit, battery_static(unit, bus_to_node=b2n_arg, bus_per_node=bat_bus_map)

            bat_to_convert, jl_static = static.get(
                ("battery", key), (bat, updated, b2n_arg, bat_bus_map), build_battery)

            bat_avail = self._storage_availability(
                battery_availability_key(key), bat.availability_file, num_nodes,
                resolution_hours, f"Battery {key!r}")
            jl_bat = battery_with_availability(jl_static, bat_avail,
                                               len(bat_to_convert.capacity), b2n_arg)
            jl_once(jl, "push!")(jl_batteries, jl_bat)
            bat_order.append((key, bat_to_convert))

        # Create virtual batteries from investment units in units_config
        # These are created by _build_config_from_cumulative() for battery
        # technology investments from MasterProblem
        for key, vdata in self.units_config.items():
            if key in sys.batteries:
                continue  # Already handled above
            if vdata.get("_type") != "battery" and vdata.get("type") != "Storage":
                continue  # Not a battery
            vdata = _per_bus_unit_on_model_buses(vdata, self._reduction_map,
                                                 self.system_config.buses or [])
            cap = vdata.get("capacity", [])
            charge_pow = vdata.get("MaxChargePower", [])
            if not cap or (max(cap) < 0.01 and max(charge_pow) < 0.01):
                continue

            nn = len(cap)
            # Arrays already per bus: no node→bus expansion. Otherwise a
            # virtual battery (master investment) has its per-node capacity
            # at the node's first (canonical) bus.
            is_per_bus = vdata.get('_is_per_bus', False)
            v_b2n = None if is_per_bus and b2n_arg is not None else b2n_arg

            def build_virtual_battery(key=key, vdata=vdata, nn=nn, v_b2n=v_b2n):
                cap, charge_pow = vdata.get("capacity", []), vdata.get("MaxChargePower", [])
                # Operating fields of the battery technology it was built from
                # (battery_technology_unit_fields)
                unit = BatteryConfig(
                    name=vdata.get("name", key),
                    type="Storage",
                    fuel="None",
                    reservable=vdata.get("reservable", True),
                    inter_period_linking=vdata.get("inter_period_linking", True),
                    spillage=vdata.get("spillage", True),
                    risk_coefficient=vdata.get("risk_coefficient", [1.0]),
                    capacity=cap,
                    MaxChargePower=charge_pow,
                    MaxDischargePower=vdata.get("MaxDischargePower", charge_pow),
                    efficiency_charge=vdata.get("efficiency_charge", [0.95] * nn),
                    efficiency_discharge=vdata.get("efficiency_discharge", [0.95] * nn),
                    soc_initial=vdata.get("soc_initial", [0.5] * nn),
                    max_DoD=vdata.get("max_DoD", [0.9] * nn),
                    rated_power=charge_pow,  # BatteryConfig requires rated_power
                    ramp_up=vdata.get("ramp_up", [0.0] * nn),
                    ramp_down=vdata.get("ramp_down", [0.0] * nn),
                    fixed_cost=vdata.get("fixed_cost", [0.0] * nn),
                    maintenance_cost=vdata.get("maintenance_cost", [0.0] * nn),
                    inertia=vdata.get("inertia", [0.0] * nn),
                    life_time=vdata.get("life_time", [999] * nn),
                    initial_age=vdata.get("initial_age", [0] * nn),
                    degradation_rate=vdata.get("degradation_rate", [0.0] * nn),
                    decommissioning_cost=vdata.get("decommissioning_cost", [0.0] * nn),
                    invest_cost=[0.0] * nn,
                    invest_max_power=[0.0] * nn,
                    throughput_degradation_cost=vdata.get("throughput_degradation_cost", [0.0] * nn),
                    current_type=vdata.get("current_type", "DC"),
                    availability_file=vdata.get("availability_file") or vdata.get("Availability"),
                )
                return unit, battery_static(unit, bus_to_node=v_b2n)

            vbat, jl_static = static.get(
                ("virtual battery", key), (vdata, v_b2n), build_virtual_battery)
            # Cached under the technology's file name by the runner
            v_avail = self._storage_availability(
                vbat.availability_file or "", vbat.availability_file, num_nodes,
                resolution_hours, f"Battery technology unit {key!r}")
            if is_per_bus and b2n_arg is not None and v_avail is not None:
                # Lay the per-node profile on the buses
                v_avail = expand_node_to_bus_matrix(v_avail, bus_to_node_0idx)
            jl_vbat = battery_with_availability(jl_static, v_avail, nn, v_b2n)
            jl_once(jl, "push!")(jl_batteries, jl_vbat)
            bat_order.append((key, vbat))
            logger.info(f"Virtual bat: {vdata.get('name', key)}, "
                       f"power={charge_pow} MW, capacity={cap} MWh")

        # Build cost curve dicts for generators and batteries
        jl_gen_cost_curves = build_gen_cost_curves_dict(
            gen_order, [], num_buses,
            bus_to_node=bus_to_node_0idx if need_expansion else None,
            gen_bus_per_node=gen_bus_per_node,
            per_bus_keys=per_bus_gen_keys,
        )
        jl_bat_cost_curves = build_bat_cost_curves_dict(
            bat_order, num_buses,
            bus_to_node=bus_to_node_0idx if need_expansion else None,
            bat_bus_per_node=bat_bus_per_node,
        )

        # Convert network (pass actual distances + per-line data + buses)
        network = (
            (sys.nodes, sys.dc_power_flow, sys.fuel_transport_distances),
            dict(
                transmission_lines_geo=sys.transmission_lines_geo or None,
                transformers=sys.transformers or None,
                acdc_converters=getattr(sys, 'acdc_converters', None) or None,
                freq_converters=getattr(sys, 'freq_converters', None) or None,
                buses=sys.buses or None,
                s_base_mva=system_s_base(sys),
                interfaces=sys.transmission_interfaces,
            ))
        jl_network = static.get(
            "network", network, lambda: convert_network_config(*network[0], **network[1]))

        # Convert temporal config (already retrieved above)
        jl_temporal = convert_temporal_config(temporal, self.hours)

        # Get solver config
        solver = self.esfex_config.solver if self.esfex_config else SolverConfig()

        # Create CO2 factors dictionary from fuels config
        fuel_co2 = {}
        if sys.fuels:
            for fuel_name, fuel_config in sys.fuels.items():
                if fuel_config.emission_factor > 0:
                    fuel_co2[fuel_name] = fuel_config.emission_factor

        # Convert fuel_co2 to Julia Dict{String, Float64}
        jl_fuel_co2 = jl_once(jl, "Dict{String, Float64}")(fuel_co2) if fuel_co2 else jl_once(jl, "Dict{String, Float64}")()

        # Convert sectoral demand to Julia
        jl_sectoral = jl_once(jl, "Dict{String, Matrix{Float64}}")()
        if self.sectoral_demand:
            for sector_name, sector_arr in self.sectoral_demand.items():
                jl_sectoral[sector_name] = py_to_julia_matrix(sector_arr)

        # Build sectoral criticality from config
        jl_crit = {}
        crit_map = {
            "critical": sys.criticality_penalties.critical,
            "high": sys.criticality_penalties.high,
            "medium": sys.criticality_penalties.medium,
            "low": sys.criticality_penalties.low,
        }
        # Flexible sectors can shift up to flexibility_ratio of their demand
        # by up to delay_tolerance hours.
        jl_shift_ratio = jl_once(jl, "Dict{String, Float64}")()
        jl_shift_delay = jl_once(jl, "Dict{String, Int}")()
        if sys.electric_demand:
            for sector_name, sector_cfg in sys.electric_demand.items():
                level = getattr(sector_cfg, 'criticality', 'medium')
                jl_crit[sector_name] = crit_map.get(level, crit_map['medium'])
                ratio = float(getattr(sector_cfg, 'flexibility_ratio', 0.0))
                delay = int(getattr(sector_cfg, 'delay_tolerance', 0))
                if getattr(sector_cfg, 'is_flexible', False) and ratio > 0 and delay > 0:
                    jl_shift_ratio[sector_name] = ratio
                    jl_shift_delay[sector_name] = delay
        jl_sectoral_criticality = jl_once(jl, "Dict{String, Float64}")()
        for k, v in jl_crit.items():
            jl_sectoral_criticality[k] = float(v)

        # Build EV config if available
        jl_ev_config = jl_once(jl, "nothing")
        ev_config_data = self.kwargs.get('ev_config_data')
        if ev_config_data is not None:
            # Compute initial SOC per node (MWh)
            num_vehicles = ev_config_data['num_vehicles']
            target_soc = float(ev_config_data.get('target_soc', 0.8))
            bat_cap_kwh = float(ev_config_data['battery_capacity_kwh'])
            # EV_initial_soc per node (it used to be ignored: always target_soc),
            # kept within the fleet's SOC limits
            lo = float(ev_config_data.get('min_soc', 0.0))
            hi = float(ev_config_data.get('max_soc', 1.0))
            fracs = ev_config_data.get('initial_soc_fraction') or [target_soc] * len(num_vehicles)
            initial_soc = [min(max(float(f), lo), hi) * bat_cap_kwh * nv / 1000.0
                           for f, nv in zip(fracs, num_vehicles)]

            jl_ev_config = ESFEX.EVConfig(
                py_to_julia_vector(num_vehicles),
                bat_cap_kwh,
                float(ev_config_data['max_charge_power_kw']),
                float(ev_config_data['max_discharge_power_kw']),
                float(ev_config_data['charge_efficiency']),
                float(ev_config_data['discharge_efficiency']),
                float(ev_config_data['min_soc']),
                float(ev_config_data.get('max_soc', 1.0)),
                target_soc,
                py_to_julia_matrix(ev_config_data['availability_profile']),
                py_to_julia_matrix(ev_config_data['driving_consumption_profile']),
                float(ev_config_data.get('v2g_compensation', 0.0)),
                float(ev_config_data.get('loss_penalty', sys.penalties.ev_loss)),
                py_to_julia_vector(initial_soc),
            )

        # Electrolyzers, in config order (results follow the same order).
        # The Julia electrolyzer is indexed by bus; its config lists are per
        # node. Map them like generators: capacity at the node's first bus,
        # properties replicated to every bus of the node.
        jl_electrolyzers = jl_once(jl, "Vector{ElectrolyzerConfig}")()
        electrolyzers = getattr(sys, 'electrolyzers', None) or {}

        def _elz(values, mode="property"):
            values = [float(v) for v in values]
            if b2n_arg is None:
                return values
            return expand_node_to_bus_array(values, b2n_arg, mode=mode)

        for e in electrolyzers.values():
            jl_elz = ESFEX.ElectrolyzerConfig(
                py_to_julia_vector(_elz(e.rated_power, "capacity")),
                py_to_julia_vector(_elz(e.eff_at_rated)),
                py_to_julia_vector(_elz(e.eff_at_min)),
                float(e.energy_per_kg_h2),
                py_to_julia_vector(_elz(e.ramp_up)),
                py_to_julia_vector(_elz(e.ramp_down)),
                py_to_julia_vector(_elz(e.invest_cost)),
                py_to_julia_vector(_elz(e.invest_max_power, "capacity")),
                py_to_julia_vector(_elz(e.fixed_cost)),
                py_to_julia_vector(_elz(e.variable_cost)),
                float(e.water_cost),
                py_to_julia_vector(_elz(e.life_time)),
                int(e.lead_time),
            )
            jl_once(jl, "push!")(jl_electrolyzers, jl_elz)

        # N-1 security: apply_to_modes lists simulation modes, so a
        # development run is "development" whatever its dispatch formulation
        n1 = self.esfex_config.n1_security if self.esfex_config else N1SecurityConfig()
        n1_enabled = n1.enabled and self.run_mode in n1.apply_to_modes

        # Rolling-horizon boundary conditions for the seam with the previous
        # window. Each boundary entry has shape (gen × bus) at the last
        # timestep of the previous window. Missing → Julia uses safe defaults
        # (units off, no t=1 ramp constraint, configured reservoir initial).
        def _np2d_to_jl_gen_bus_dict(arr) -> Any:
            """numpy (gen × bus) → Julia Dict{Int, Dict{Int, Float64}}."""
            if arr is None:
                return jl_once(jl, "Dict{Int, Dict{Int, Float64}}")()
            a = np.asarray(arr, dtype=float)
            if a.ndim != 2:
                return jl_once(jl, "Dict{Int, Dict{Int, Float64}}")()
            # One call for the matrix: an entry at a time was 17,000 calls
            # into Julia per window of a 136-bus case.
            return jl_once(jl, _UNIT_BUS_DICT)(py_to_julia_matrix(a))

        def _to_model_buses(arr):
            # Boundary state (unit × bus, × step for the commitment) comes
            # from results expanded to the original buses; with network
            # reduction this model is built on the reduced ones, so keep the
            # retained buses in reduced order.
            rm = self._reduction_map
            if (arr is not None and rm is not None and np.ndim(arr) >= 2
                    and np.shape(arr)[1] == rm.n_original_buses):
                return np.asarray(arr)[:, rm.retained_original_indices]
            return arr

        status_before = _to_model_buses(self.boundary_conditions.get('gen_status_before'))
        jl_gen_status_before = py_to_julia_array3(
            np.zeros((0, 0, 0)) if status_before is None else status_before)
        jl_gen_output_prev = _np2d_to_jl_gen_bus_dict(
            _to_model_buses(self.boundary_conditions.get('gen_output_prev')))
        jl_reservoir_level = _np2d_to_jl_gen_bus_dict(
            _to_model_buses(self.boundary_conditions.get('reservoir_level')))
        # Level the year's mid-term schedule has at the end of this window
        # (unit × bus, MWh-eq): a soft minimum. Absent: no schedule, the
        # reservoirs are cyclic within the window.
        _res_end_min = self.boundary_conditions.get('reservoir_level_end_min')
        jl_reservoir_end_min = (jl.nothing if _res_end_min is None else
                                _np2d_to_jl_gen_bus_dict(_to_model_buses(_res_end_min)))
        # Battery SOC carried from the previous window (battery × bus, MWh),
        # in Julia battery order (existing then virtual, as pushed above).
        jl_battery_soc_prev = _np2d_to_jl_gen_bus_dict(
            _to_model_buses(self.boundary_conditions.get('battery_soc')))
        # Battery discharge / charge (MW) at the previous window's last step,
        # for the batteries' ramp limits at t=1.
        jl_battery_discharge_prev = _np2d_to_jl_gen_bus_dict(
            _to_model_buses(self.boundary_conditions.get('battery_discharge_prev')))
        jl_battery_charge_prev = _np2d_to_jl_gen_bus_dict(
            _to_model_buses(self.boundary_conditions.get('battery_charge_prev')))
        # End-of-year SOC floor (battery × bus, MWh), set on the last window.
        jl_bat_soc_end_min = _np2d_to_jl_gen_bus_dict(
            _to_model_buses(self.boundary_conditions.get('battery_soc_end_min')))

        # Centralised deterministic-outage masks for non-generator elements,
        # each aligned to that element's Julia push order (generators fold their
        # outage into `availability` instead). Empty dict ⇒ no masking.
        jl_outage_masks = jl_once(jl, "Dict{String, Any}")()
        # Batteries: position-indexed matrix (unfiltered push order).
        bat_mask = build_outage_mask_matrix(
            bat_windows_by_key,
            [k for k, _ in bat_order],
            outage_hour0, self.hours, resolution_hours,
        )
        if bat_mask is not None:
            jl_once(jl, "setindex!")(
                jl_outage_masks, py_to_julia_matrix(bat_mask), "battery")
        # Lines: id-addressed (multi-stage filtered) → Dict{line_id → factor}.
        line_masks = build_outage_mask_by_id(
            outage_by_type.get("line", {}),
            outage_hour0, self.hours, resolution_hours,
        )
        if line_masks is not None:
            jl_line_masks = jl_once(jl, "Dict{String, Vector{Float64}}")()
            for lid, fac in line_masks.items():
                jl_once(jl, "setindex!")(
                    jl_line_masks, py_to_julia_vector(fac), str(lid))
            jl_once(jl, "setindex!")(jl_outage_masks, jl_line_masks, "line")
        # Electrolyzers: position-indexed matrix in config order (whole unit).
        elz_windows = outage_by_type.get("electrolyzer", {})
        if any(n is not None for ns in outage_nodes.get("electrolyzer", {}).values() for n in ns):
            logger.warning("Outage window on one node of an electrolyzer: electrolyzer "
                           "outages apply to the whole unit.")
        elz_mask = build_outage_mask_matrix(
            elz_windows, list(electrolyzers.keys()),
            outage_hour0, self.hours, resolution_hours,
        )
        if elz_mask is not None:
            jl_once(jl, "setindex!")(
                jl_outage_masks, py_to_julia_matrix(elz_mask), "electrolyzer")
        # Converters (AC/DC, frequency) and transformers: id-addressed by name.
        for _cat in ("acdc_converter", "freq_converter", "transformer"):
            _m = build_outage_mask_by_id(
                outage_by_type.get(_cat, {}),
                outage_hour0, self.hours, resolution_hours,
            )
            if _m is not None:
                _jl_m = jl_once(jl, "Dict{String, Vector{Float64}}")()
                for _id, _fac in _m.items():
                    jl_once(jl, "setindex!")(_jl_m, py_to_julia_vector(_fac), str(_id))
                jl_once(jl, "setindex!")(jl_outage_masks, _jl_m, _cat)

        # The year's RE target: one for the network (a number), or one per
        # system of a merged multi-system run (a list, in the systems' order)
        _re_target = self.re_penetration_target_override
        system_re_targets = ([float(x) for x in _re_target]
                             if isinstance(_re_target, (list, tuple, np.ndarray)) else [])

        # The stretches of steps the RE target is held over (1-based in Julia)
        jl_re_target_ranges = jl_once(jl, "Vector{Tuple{Int, Int}}")()
        for first, last in self.re_target_ranges:
            jl_once(jl, "(v, a, b) -> push!(v, (Int(a), Int(b)))")(
                jl_re_target_ranges, first + 1, last + 1)

        load_solver_package(solver.name)

        # Create input struct using keyword constructor
        jl_input = ESFEX.PowerSystemInput(
            name=sys.name,
            year=self.year,
            base_year=self.base_year,
            network=jl_network,
            generators=jl_generators,
            batteries=jl_batteries,
            demand=py_to_julia_matrix(self.demand),
            sectoral_demand=jl_sectoral,
            temporal=jl_temporal,
            loss_of_load_penalty=float(sys.penalties.loss_of_load),
            loss_of_reserve_static=float(sys.penalties.loss_of_reserve_static),
            loss_of_reserve_dynamic=float(sys.penalties.loss_of_reserve_dynamic),
            co2_cost=float(sys.penalties.co2_cost),
            curtailment_cost=float(getattr(sys.penalties, 'curtailment_cost', 20.0)),
            re_penetration_target=(0.0 if system_re_targets
                                   else float(self.re_penetration_target_override or 0.0)),
            re_penetration_targets=py_to_julia_vector(system_re_targets),
            re_target_ranges=jl_re_target_ranges,
            co2_budget=float(sys.co2_budget.annual_budget) if sys.co2_budget.enabled else float("inf"),
            inertia_limit=float(sys.inertia_limit_threshold),
            mode=self.mode,
            solver_name=solver.name,
            threads=solver.threads,
            time_limit=float(solver.time_limit),
            gap=solver.gap,
            verbose=solver.verbose,
            solver_options=_solver_options_to_julia(solver.options, solver.name),
            outage_masks=jl_outage_masks,
            fuel_co2=jl_fuel_co2,
            ev_config=jl_ev_config,
            electrolyzers=jl_electrolyzers,
            sectoral_criticality=jl_sectoral_criticality,
            sectoral_delay_tolerance=jl_shift_delay,
            sectoral_flexibility_ratio=jl_shift_ratio,
            loss_of_inertia_penalty=float(sys.penalties.loss_of_inertia),
            n1_security_enabled=n1_enabled,
            n1_transmission_enabled=n1.transmission_enabled,
            n1_generation_enabled=n1.generation_enabled,
            n1_transmission_reserve_factor=n1.transmission_reserve_factor,
            n1_generation_reserve_type=n1.generation_reserve_type,
            n1_generation_reserve_percentage=n1.generation_reserve_percentage,
            n1_scopf_enabled=n1.scopf_enabled,
            n1_corrective_enabled=n1.corrective_enabled,
            # Rolling-horizon seam: per-window-N initial state from window N-1.
            # Empty (no boundary) in the first window of every year.
            generator_status_before=jl_gen_status_before,
            generator_output_prev=jl_gen_output_prev,
            reservoir_level_prev=jl_reservoir_level,
            reservoir_level_end_min=jl_reservoir_end_min,
            battery_soc_prev=jl_battery_soc_prev,
            battery_discharge_prev=jl_battery_discharge_prev,
            battery_charge_prev=jl_battery_charge_prev,
            # Penalty coefficients from config (B4)
            fre_penetration_penalty=float(getattr(sys.penalties, 'fre_penetration_loss', 100.0)),
            rooftop_curtailment_penalty=float(getattr(sys.penalties, 'rooftop_curtailment', 5.0)),
            co2_budget_violation_penalty=float(getattr(sys.penalties, 'co2_budget_violation', 500.0)),
            # Demand constraints — load shedding bounded to fraction of demand
            # Electricity price for time-varying V2G compensation and flex demand benefit
            electricity_price=py_to_julia_vector(
                list(self.kwargs.get('electricity_price', [])[:self.hours])
                if self.kwargs.get('electricity_price') else []
            ),
            # Configurable parameters (previously hardcoded)
            soc_end_tolerance=float(getattr(sys, 'soc_end_tolerance', 0.05)),
            # Operational rolling windows chain SOC across windows via boundary
            # conditions; the per-window cyclic constraint must be off. Only the
            # year's last window gets a (soft) floor back to the year-start SOC.
            cyclic_end_soc=False,
            bat_soc_end_min=jl_bat_soc_end_min,
            bat_soc_end_min_cyclic=bool(self.boundary_conditions.get('battery_soc_end_cyclic', False)),
            min_cycling_ratio=float(getattr(sys, 'min_cycling_ratio', 0.8)),
            min_cycling_period_days=float(getattr(sys, 'min_cycling_period_days', 7.0)),
            reserve_static_default_ratio=_operating_reserve(sys)[0],
            reserve_static_requirement=_build_reserve_requirement_dict(
                _operating_reserve(sys)[1]),
            reserve_dynamic_requirement=_build_reserve_requirement_dict(
                _operating_reserve(sys)[2]),
            reserve_duration=_build_reserve_duration_dict(sys),
            demand_shift_cost_rate=float(getattr(sys, 'demand_shift_cost_rate', 0.1)),
            dynamic_reserve_contribution=float(getattr(sys, 'dynamic_reserve_contribution', 0.5)),
            # Transmission loss model
            loss_model=sys.dc_power_flow.loss_model,
            pwl_loss_tolerance_mw=float(sys.dc_power_flow.pwl_loss_tolerance_mw),
            # Rooftop solar generation (hours × nodes matrix, or nothing)
            rooftop_generation=py_to_julia_matrix(self.rooftop_generation) if self.rooftop_generation is not None else jl_once(jl, "nothing"),
            # Bidding/offer curves (PWL cost decomposition)
            gen_cost_curves=jl_gen_cost_curves,
            bat_cost_curves=jl_bat_cost_curves,
            # ACOPF configuration
            power_flow_mode=str(getattr(sys, 'power_flow_mode', 'dcopf')),
            acopf_base_mva=float(getattr(sys.ac_power_flow, 'base_mva', 100.0)),
            acopf_v_min=float(getattr(sys.ac_power_flow, 'voltage_min_pu', 0.90)),
            acopf_v_max=float(getattr(sys.ac_power_flow, 'voltage_max_pu', 1.10)),
            acopf_default_power_factor=float(getattr(sys.ac_power_flow, 'default_power_factor', 0.85)),
            acopf_load_power_factor=float(getattr(sys.ac_power_flow, 'load_power_factor', 0.9)),
            acopf_q_slack_penalty=float(getattr(sys.ac_power_flow, 'q_slack_penalty', 100.0)),
            acopf_min_reactance_pu=float(getattr(sys.ac_power_flow, 'min_reactance_pu', 0.01)),
            acopf_tap_ratio_min=float(getattr(sys.ac_power_flow, 'tap_ratio_min', 0.5)),
            acopf_tap_ratio_max=float(getattr(sys.ac_power_flow, 'tap_ratio_max', 2.0)),
            acopf_q_min_ratio=float(getattr(sys.ac_power_flow, 'q_min_ratio', 0.5)),
            gen_q_limits=_build_gen_q_limits(sys),
            gen_q_limits_min=_build_gen_q_limits_min(sys),
            co2_budget_groups=self._co2_budget_groups(sys, ESFEX),
            node_data=_node_data(sys.own_values()),
        )

        return jl_input

    @staticmethod
    def _co2_budget_groups(sys, ESFEX):
        """Per-system CO2 budgets of a merged run as ``CO2BudgetGroup``s.

        Empty for a single system: the dispatch then uses ``co2_budget`` and
        ``co2_budget_violation_penalty`` over all nodes.
        """
        jl = get_julia()
        groups = jl_once(jl, "Vector{CO2BudgetGroup}")()
        for b in getattr(sys, "co2_budget_by_system", None) or []:
            nodes = ([b.first_node + k + 1 for k in range(b.num_nodes)]  # 1-indexed
                     + [n + 1 for n in b.extra_nodes])
            jl_once(jl, "push!")(groups, ESFEX.CO2BudgetGroup(
                str(b.system),
                py_to_julia_int_vector(nodes),
                float(b.annual_budget) if b.enabled else float("inf"),
                float(b.violation_penalty),
            ))
        return groups

    def write_lp(self, filepath: str) -> str:
        """
        Export the model for debugging: to *filepath* (an ``.lp`` file) when
        the LP format holds it, otherwise to the same name with ``.mof.json``
        (cones of the SOC/QC relaxations, SDP, polar AC; Julia's
        ``write_debug_model``). The file holds every row: the stored energy
        behind the batteries' reserve, which a solve writes where its
        solution lacks it, goes into the model first.

        Args:
            filepath: Path of the LP file

        Returns:
            The path written.
        """
        jl = get_julia()

        if self._jl_model is None:
            raise RuntimeError("Model not built. Call build_model() first.")

        written = str(jl_once(jl, "ESFEX.write_debug_model")(
            self._jl_model, filepath.replace(chr(92), "/")))

        logger.debug(f"PowerSystem model exported to: {written}")
        return written

    def solve(self) -> int:
        """
        Solve the optimization model.

        Returns:
            PuLP-compatible status code (1 = optimal)
        """
        import time as _time
        jl = get_julia()

        if self._jl_model is None:
            raise RuntimeError("Model not built. Call build_model() first.")

        logger.debug("Solving Julia model...")

        # Solve as the master is solved: a solve that ends NUMERICAL_ERROR,
        # SUBOPTIMAL or OTHER_ERROR is solved once more with the solver's
        # dispatch retry parameters (Gurobi's homogeneous barrier, HiGHS's
        # dual simplex; ESFEX.optimize_dispatch!). No fallback to another
        # solver.
        jl_once(jl, "using JuMP")
        self._solution = None
        t0 = _time.perf_counter()
        jl_once(jl, "(m, label) -> ESFEX.optimize_dispatch!(m; label = label)")(
            self._jl_model, self._window_label())
        t_solve = _time.perf_counter() - t0
        logger.info(f"⏱ PowerSystem solve: {t_solve:.2f}s")
        # The runner sums the windows' line losses per year
        self.loss_totals = line_loss_totals(self._jl_model)
        if self.loss_totals:
            logger.debug(f"{self._window_label()}: line losses {self.loss_totals}")

        status_code = self._map_termination_status(jl)

        # Cost of N-1 security (opt-in): re-solve a copy without the N-1
        # constraints; extract_solution reports the objective difference.
        if status_code == 1 and self._n1_security_cost_requested():
            try:
                t0 = _time.perf_counter()
                cost = float(jl_once(jl, "compute_n1_security_cost!")(
                    self._jl_model, self._jl_input))
                logger.info(
                    f"⏱ N-1 security cost re-solve: {_time.perf_counter() - t0:.2f}s "
                    f"(cost=${cost:,.0f})")
            except Exception as exc:
                logger.warning(f"N-1 security cost skipped due to bridge error: {exc}")

        # UC dual recovery (Ruta A v2): MIPs have no duals, so a UC solve
        # otherwise produces ``prices = 0`` in the HDF5 export. We clone
        # the model (``recover_uc_duals_via_copy``), fix ``gen_status``
        # at the MIP incumbent on the copy, re-solve the copy as LP, and
        # read balance-constraint duals there. The original model is not
        # mutated, so downstream ``extract_solution`` continues to work
        # exactly as before.
        #
        # No-ops for LP runs (development / economic_dispatch) because
        # ``vars.gen_status === nothing`` then. For UC runs, returns
        # ``None`` on any failure path → ``self._recovered_prices``
        # stays ``None`` → ``get_solution_values`` doesn't override the
        # zeros and the HDF5 export looks the same as before this fix.
        self._recovered_prices = None
        if status_code == 1 and self._jl_vars is not None:
            try:
                ESFEX = get_esfex_module()
                t0 = _time.perf_counter()
                jl_prices = ESFEX.recover_uc_duals_via_copy(
                    self._jl_model, self._jl_vars, self._jl_input,
                )
                t_recover = _time.perf_counter() - t0
                if jl_prices is not None:
                    import numpy as _np
                    self._recovered_prices = _np.asarray(jl_prices)
                    logger.info(
                        f"⏱ UC dual recovery: {t_recover:.2f}s "
                        f"(prices shape={self._recovered_prices.shape})"
                    )
            except Exception as exc:
                logger.warning(
                    f"UC dual recovery skipped due to bridge error: {exc}"
                )

        return status_code

    def _n1_security_cost_requested(self) -> bool:
        """``n1_security.compute_security_cost`` is on and N-1 applies to this run's mode."""
        n1 = getattr(self.esfex_config, "n1_security", None) if self.esfex_config else None
        return bool(n1 is not None and n1.enabled and n1.compute_security_cost
                    and self.run_mode in n1.apply_to_modes)

    def _window_label(self) -> str:
        """This dispatch window in log messages: its number counted from 1,
        as the runner's progress shows it (when the runner gives its index,
        ``window``, counted from 0), year and first hour."""
        window = self.kwargs.get("window")
        where = f"{self.year}, from hour {self.start_hour}"
        return (f"Dispatch window {window + 1} ({where})" if window is not None
                else f"Dispatch ({where})")

    def _map_termination_status(self, jl) -> int:
        """Map JuMP termination status to PuLP-compatible code.

        ``OPTIMAL`` / ``LOCALLY_SOLVED`` return success. ``LOCALLY_SOLVED``
        from an LP or MIP solver (Gurobi's ``SUBOPTIMAL``: the barrier
        stalled short of its tolerances) is what remains after the retry of
        ``optimize_dispatch!``: its feasible point is kept with a warning that
        names the window; it is the normal answer of a local NLP solver
        (Ipopt), kept without one. A solver that stops at
        a resource LIMIT (time / nodes / iterations) but holds a FEASIBLE primal
        point is also accepted: an operational dispatch that meets demand is a
        valid result, and discarding it turns a slow-but-solved window into a
        total run failure (a large 72 h UC would grind the last ~2 % of the MIP
        gap for the whole time limit, then fail — throwing away a usable
        dispatch). The optimality gap is logged loudly so the result is not
        mistaken for a proven optimum; loosen ``solver.gap`` or raise
        ``solver.time_limit`` to close it. INFEASIBLE / UNBOUNDED stay failures.
        """
        model = self._jl_model
        status = jl_once(jl, "termination_status")(model)
        status_str = str(status)
        logger.info(f"Solve completed with status: {status_str}")

        if "OPTIMAL" in status_str:
            return 1
        elif "DUAL_INFEASIBLE" in status_str or "UNBOUNDED" in status_str:
            return -2
        elif "INFEASIBLE" in status_str:
            self._dump_iis_if_requested(jl, model)
            return -1

        try:
            primal_status = str(jl_once(jl, "primal_status")(model))
        except Exception:
            primal_status = "NO_SOLUTION"
        if ("LOCALLY_SOLVED" in status_str
                and primal_status.split(".")[-1] == "FEASIBLE_POINT"):
            try:
                local_solver = str(jl_once(jl, "solver_name")(model)) == "Ipopt"
            except Exception:
                local_solver = False
            if not local_solver:
                logger.warning(
                    f"{self._window_label()}: the solver stopped short of optimal "
                    f"({status_str}, Gurobi's SUBOPTIMAL) after one more solve; "
                    "keeping its feasible point, whose cost may lie above the "
                    "optimum.")
            return 1

        # Accept a feasible incumbent found before a resource limit was hit.
        if _accept_limit_incumbent(
            jl, model, status_str, primal_status, "The dispatch solver",
            "loosen solver.gap or raise solver.time_limit to close the gap.",
        ):
            return 1

        # Diagnose anything else as a failure (no fallback, no acceptance)
        try:
            dual_status = str(jl_once(jl, "dual_status")(model))
            logger.error(
                f"Solver failed with non-optimal termination: {status_str}, "
                f"primal={primal_status}, dual={dual_status}"
            )
        except Exception:
            pass
        return 0

    def _dump_iis_if_requested(self, jl, model) -> None:
        """Compute Gurobi IIS for an infeasible JuMP model and log constraints.

        Triggered when env ``ESFEX_DUMP_IIS=1`` is set. Only runs once per
        process to keep logs small; subsequent infeasibilities are skipped.
        """
        import os
        if os.environ.get("ESFEX_DUMP_IIS") != "1":
            return
        if getattr(self.__class__, "_iis_already_dumped", False):
            logger.warning("IIS already dumped earlier in this process — skipping")
            return
        try:
            from datetime import datetime
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_dir = os.environ.get("ESFEX_IIS_DIR", "/tmp")
            os.makedirs(out_dir, exist_ok=True)
            lp_path = os.path.join(out_dir, f"esfex_infeasible_{ts}.lp")
            jl_once(jl, "write_to_file")(model, lp_path)
            logger.error(f"Infeasible LP written to: {lp_path}")
            jl_once(jl, "compute_conflict!")(model)
            conflict = [str(nm) for nm in jl.seval("""
                m -> begin
                    found = String[]
                    for (F, S) in list_of_constraint_types(m)
                        for c in all_constraints(m, F, S)
                            st = MOI.get(m, MOI.ConstraintConflictStatus(), c)
                            st == MOI.IN_CONFLICT || continue
                            # A variable's bound has no name: as it reads
                            nm = JuMP.name(c)
                            push!(found, isempty(nm) ? string(c) : nm)
                        end
                    end
                    found
                end
            """)(model)]
            n_conf = len(conflict)
            logger.error(f"IIS contains {n_conf} constraints in conflict")
            if n_conf > 0:
                logger.error("Sample IIS constraints:")
                for nm in conflict[:80]:
                    logger.error(f"  IIS: {nm}")
                iis_path = os.path.join(out_dir, f"esfex_iis_{ts}.txt")
                with open(iis_path, "w") as fh:
                    for nm in conflict:
                        fh.write(nm + "\n")
                logger.error(f"Full IIS constraint list written to: {iis_path}")
            self.__class__._iis_already_dumped = True
        except Exception as e:
            logger.error(f"Failed to dump IIS: {e}")

    def _committed_steps(self, keep_steps: Optional[int],
                         primary_energy: Optional["PrimaryEnergyAdapter"] = None):
        """The Julia ``CommittedSteps`` of the window's first *keep_steps*
        steps (primary-energy variables included), or None for the whole
        window. The operating budget and the results ask for the same ones:
        they are kept until the model is built again."""
        n_steps = int(self._jl_input.temporal.hours)
        if keep_steps is None or not 0 < int(keep_steps) < n_steps:
            return None
        asked = (int(keep_steps), primary_energy)
        if self._committed is None or self._committed[0] != asked:
            self._committed = (asked, get_esfex_module().committed_steps(
                self._jl_vars, n_steps, int(keep_steps),
                pe_vars=getattr(primary_energy, "_jl_vars", None),
                pe_temporal=getattr(primary_energy, "_jl_temporal", None)))
        return self._committed[1]

    def add_operating_budget(self, budget: float, keep_steps: Optional[int] = None,
                             primary_energy: Optional["PrimaryEnergyAdapter"] = None,
                             penalty: Optional[float] = None) -> None:
        """Cap the operating spending of the window's committed steps at
        *budget* ($): fuel, maintenance, fixed O&M and, with
        *primary_energy* (already integrated), the fuel bought and
        transported. Spending above it is penalised (COST-1,
        ``ESFEX.add_operating_budget!``) at *penalty* $ per $ (default: the
        1000 of a budget the user sets). Call after ``build_model`` and the
        primary-energy integration, before ``solve``."""
        if self._jl_model is None:
            raise RuntimeError("Model not built. Call build_model() first.")
        esfex = get_esfex_module()
        jl_once(get_julia(), "(m, b, c, p) -> ESFEX.add_operating_budget!(m, b; committed = c, penalty = p)")(
            self._jl_model, float(budget),
            self._committed_steps(keep_steps, primary_energy),
            float(esfex.OPERATING_BUDGET_PENALTY if penalty is None else penalty))

    def operating_spend_profile(self) -> np.ndarray:
        """The operating spending of each step of the solved model ($), with
        :meth:`add_operating_budget` over all its steps (the year's mid-term
        run). Empty without the budget."""
        return np.asarray([float(v) for v in get_esfex_module().operating_spend_profile(
            self._jl_model, self._jl_vars)], dtype=float)

    def add_re_growth_cap(self, caps: Sequence[Tuple], keep_steps: Optional[int] = None) -> None:
        """Hold the renewable generation of the window within what it may
        use of the year's RE growth cap (the dispatch's RE-2,
        ``ESFEX.add_window_re_cap!``): *caps* has, per system, ``(nodes,
        energy)`` or ``(nodes, energy, window)``, its nodes (0-based), the
        renewable energy the committed steps may use and, with it, what all
        the window's steps, look-ahead included, may (MWh; None: no limit on
        them). Call after ``build_model`` and the primary-energy
        integration, before ``solve``."""
        if self._jl_model is None:
            raise RuntimeError("Model not built. Call build_model() first.")
        jl = get_julia()
        jl_caps = jl_once(jl, "Vector{Tuple{Vector{Int}, Float64, Float64}}")()
        push = jl_once(jl, "(v, nodes, e, w) -> push!(v, (collect(Int, nodes), Float64(e), Float64(w)))")
        for nodes, energy, *window in caps:
            push(jl_caps, [int(n) + 1 for n in nodes], float(energy),
                 float("inf") if not window or window[0] is None else float(window[0]))
        n_steps = int(self._jl_input.temporal.hours)
        keep = n_steps if keep_steps is None else max(1, min(int(keep_steps), n_steps))
        jl_once(jl, "(m, v, i, c, k) -> ESFEX.add_window_re_cap!(m, v, i, c; keep = k)")(
            self._jl_model, self._jl_vars, self._jl_input, jl_caps, keep)

    def re_growth_cap_values(self) -> List[Tuple[float, float]]:
        """Per system of :meth:`add_re_growth_cap`, in its order: the
        renewable energy of the committed steps and the part of it above
        what they may use (MWh). Empty without the cap."""
        solution = self._solved_values()
        if solution is None:
            return []
        return [(float(e), float(o)) for e, o in get_esfex_module().window_re_cap_values(
            self._jl_model, val=solution)]

    def re_growth_cap_profile(self) -> List[np.ndarray]:
        """Per system of :meth:`add_re_growth_cap`, in its order: the
        renewable energy of each step of the solved model (MWh). Empty
        without the cap."""
        return [np.asarray([float(v) for v in steps], dtype=float)
                for steps in get_esfex_module().window_re_cap_profile(self._jl_model)]

    def get_solution_values(self, keep_steps: Optional[int] = None,
                            primary_energy: Optional["PrimaryEnergyAdapter"] = None,
                            ) -> Dict[str, Any]:
        """
        Extract solution values from the solved model.

        Args:
            keep_steps: Steps of a rolling-horizon window that are committed
                (the next window solves the rest again). The objective, the
                scalar totals and ``cost_breakdown`` then cover only those
                steps; the arrays still span the window. Default: all steps.
            primary_energy: The primary-energy block solved in the same
                model, so its costs are split by step too.

        Returns:
            Dictionary with solution values
        """
        import time as _time
        ESFEX = get_esfex_module()

        if self._jl_model is None:
            raise RuntimeError("Model not built. Call build_model() first.")

        committed = self._committed_steps(keep_steps, primary_energy)

        # Extract solution using Julia function
        t0 = _time.perf_counter()
        jl_result = ESFEX.extract_solution(self._jl_model, self._jl_vars, self._jl_input,
                                           committed=committed, solution=self._solved_values())
        t_extract = _time.perf_counter() - t0

        # Convert to Python dictionary
        t0 = _time.perf_counter()
        result = convert_power_system_result(jl_result)
        t_convert = _time.perf_counter() - t0

        # Override LMPs with the ones recovered via UC fix-and-resolve
        # on a copied model (see ``solve``). In UC runs ``energy_prices``
        # from ``extract_solution`` is all NaN because the MIP has no
        # duals; the copy-based LP solve gave us a meaningful matrix.
        # Both are duals of the balance rows, in $/MWh.
        recovered_prices = getattr(self, "_recovered_prices", None)
        if recovered_prices is not None:
            import numpy as _np
            recovered = _np.asarray(recovered_prices)
            expected = result.get("energy_prices")
            if expected is None:
                result["energy_prices"] = recovered
            elif _np.asarray(expected).shape == recovered.shape:
                result["energy_prices"] = recovered
            else:
                logger.warning(
                    "UC recovered prices shape %s does not match "
                    "expected %s: this window has no prices",
                    recovered.shape, _np.asarray(expected).shape,
                )

        _add_unattached_load_shed(result, self.demand,
                                  getattr(self, "_unattached_nodes", None),
                                  self._jl_input, keep_steps)

        # Expand results back to the original bus/line topology when
        # network reduction was applied.  All per-bus arrays (generation,
        # battery dispatch, voltage angles, prices) are padded to the
        # original bus count; per-line arrays are remapped with direction
        # and admittance-share preserved.
        t0 = _time.perf_counter()
        if self._reduction_map is not None:
            from esfex.topology import ResultExpander
            expander = ResultExpander(self._reduction_map)
            result = _expand_powersystem_result(result, expander)
        t_expand = _time.perf_counter() - t0

        logger.info(
            f"⏱ PowerSystem results: extract={t_extract:.2f}s, "
            f"convert={t_convert:.2f}s, expand={t_expand:.2f}s"
        )

        return result

    def get_objective_value(self) -> float:
        """Get the objective function value, in $."""
        jl = get_julia()

        if self._jl_model is None:
            return float("nan")

        return float(jl_once(jl, "objective_value")(self._jl_model))


def _master_co2_budget_groups(sys, ESFEX):
    """The master's annual CO2 budgets as ``CO2BudgetGroup``s, as the dispatch
    sets them: one per system of a merged run (``co2_budget_by_system``), or
    one over all nodes from ``co2_budget`` and
    ``penalties.co2_budget_violation``. Empty when no budget is enabled.
    """
    jl = get_julia()
    if getattr(sys, "co2_budget_by_system", None):
        return PowerSystemAdapter._co2_budget_groups(sys, ESFEX)
    groups = jl_once(jl, "Vector{CO2BudgetGroup}")()
    budget = getattr(sys, "co2_budget", None)
    if budget is not None and budget.enabled:
        jl_once(jl, "push!")(groups, ESFEX.CO2BudgetGroup(
            str(sys.name),
            py_to_julia_int_vector(list(range(1, sys.num_nodes + 1))),
            float(budget.annual_budget),
            float(getattr(sys.penalties, 'co2_budget_violation', 500.0)),
        ))
    return groups


def _julia_profiles(profiles: Optional[List[np.ndarray]]) -> Any:
    """*profiles* (1-D series) as a Julia ``Vector{Vector{Float64}}``."""
    jl = get_julia()
    out = jl_once(jl, "Vector{Vector{Float64}}")()
    for p in profiles or []:
        jl_once(jl, "push!")(out, py_to_julia_vector(np.asarray(p, dtype=float).ravel()))
    return out


def master_rep_day_offsets(demand: np.ndarray, num_years: int, num_days: int,
                           min_separation: int, resolution_hours: int = 1,
                           profiles: Optional[List[np.ndarray]] = None) -> List[int]:
    """Representative days of a development run, chosen once: the first
    step (0-based, within a year) of each day, the same calendar days for
    every planning year.

    Julia ``representative_day_offsets``: the peak day of the horizon-mean
    demand (the mean over the ``num_years`` yearly blocks of *demand*, steps
    of ``resolution_hours`` × nodes), then one day per segment of the year
    (``min_separation`` days apart) such that the days' mean demand and the
    days' mean of each renewable availability series in *profiles* (1-D, at
    the same resolution, one or several years) match the annual means.
    """
    ESFEX = get_esfex_module()
    resolution_hours = max(1, int(resolution_hours))
    offsets = ESFEX.representative_day_offsets(
        py_to_julia_matrix(np.asarray(demand, dtype=float)), int(num_years),
        int(num_days), int(min_separation), 24 // resolution_hours,
        HOURS_STD_YEAR // resolution_hours, profiles=_julia_profiles(profiles))
    return [int(o) for o in offsets]


def master_critical_days(demand: np.ndarray, num_years: int, num_days: int,
                         min_separation: int, resolution_hours: int = 1,
                         profiles: Optional[List[np.ndarray]] = None,
                         capacities: Optional[List[float]] = None,
                         exclude: Optional[List[int]] = None) -> tuple[List[int], float]:
    """Critical days of a development run, chosen once, and the storage firm
    hours (Julia ``critical_day_plan``).

    The ``num_days`` days (first steps, 0-based, within a year; the most
    critical first) with the largest net load, the day mean of the
    horizon-mean system demand over its annual mean minus the renewable
    supply over its annual mean (the *profiles*, 1-D at the same
    resolution, weighted by the MW behind each, *capacities*), skipping the
    days already modelled (*exclude*) and ``min_separation`` days apart.
    The hours are the longest stretch without solar on those days (the
    longest stretch with renewable supply below demand without a solar
    profile; 4 h without renewable profiles).
    """
    ESFEX = get_esfex_module()
    resolution_hours = max(1, int(resolution_hours))
    offsets, hours = ESFEX.critical_day_plan(
        py_to_julia_matrix(np.asarray(demand, dtype=float)), int(num_years),
        int(num_days), int(min_separation), 24 // resolution_hours,
        HOURS_STD_YEAR // resolution_hours, profiles=_julia_profiles(profiles),
        capacities=py_to_julia_vector([float(c) for c in capacities or []]),
        exclude=py_to_julia_int_vector([int(o) for o in exclude or []]))
    return [int(o) for o in offsets], float(hours)


def master_nearest_days(demand: np.ndarray, num_years: int, offsets: List[int],
                        resolution_hours: int = 1,
                        profiles: Optional[List[np.ndarray]] = None,
                        capacities: Optional[List[float]] = None) -> List[int]:
    """For each day of the year, the position in *offsets* (first steps,
    0-based within a year) of the modelled day most like it (Julia
    ``nearest_modelled_day``): the Euclidean distance between the days'
    steps of the horizon-mean system demand over its annual mean and of the
    renewable supply index (*profiles* weighted by the MW behind each,
    *capacities*), the two series the critical days are chosen on. A
    modelled day is its own nearest. Positions are 0-based."""
    ESFEX = get_esfex_module()
    resolution_hours = max(1, int(resolution_hours))
    nearest = ESFEX.nearest_modelled_day(
        py_to_julia_matrix(np.asarray(demand, dtype=float)), int(num_years),
        py_to_julia_int_vector([int(o) for o in offsets]),
        24 // resolution_hours, HOURS_STD_YEAR // resolution_hours,
        profiles=_julia_profiles(profiles),
        capacities=py_to_julia_vector([float(c) for c in capacities or []]))
    return [int(k) - 1 for k in nearest]


def master_day_weights(demand: np.ndarray, num_years: int, offsets: List[int],
                       critical_offsets: List[int], resolution_hours: int = 1,
                       profiles: Optional[List[np.ndarray]] = None,
                       prior: Optional[List[float]] = None,
                       capacities: Optional[List[float]] = None) -> List[float]:
    """Days of the year each representative day (or TSAM period, *offsets*)
    and then each critical day stands for (Julia
    ``representative_day_weights``): each critical day, the days of the year
    more like it than like any other modelled day, itself included
    (``master_nearest_days``, *profiles* weighted by *capacities*); the
    representative days share the rest, from their *prior* weights (equal
    when None), corrected so the year keeps the demand and renewable energy
    of the representative days alone."""
    ESFEX = get_esfex_module()
    resolution_hours = max(1, int(resolution_hours))
    weights = ESFEX.representative_day_weights(
        py_to_julia_matrix(np.asarray(demand, dtype=float)), int(num_years),
        py_to_julia_int_vector([int(o) for o in offsets]),
        py_to_julia_int_vector([int(o) for o in critical_offsets]),
        24 // resolution_hours, HOURS_STD_YEAR // resolution_hours,
        profiles=_julia_profiles(profiles),
        prior=py_to_julia_vector([float(w) for w in prior or []]),
        capacities=py_to_julia_vector([float(c) for c in capacities or []]))
    return [float(w) for w in weights]


def master_rep_day_ratios(demand: np.ndarray, num_years: int, offsets: List[int],
                          resolution_hours: int = 1,
                          profiles: Optional[List[np.ndarray]] = None,
                          weights: Optional[List[float]] = None) -> List[float]:
    """Mean on the representative days (or TSAM periods, weighted by
    *weights*) starting at *offsets* over the annual mean, for the
    horizon-mean demand and then each of *profiles* (Julia
    ``representative_day_ratios``). 1.0 means the master's year has the real
    year's energy; NaN for a series that is zero all year."""
    ESFEX = get_esfex_module()
    resolution_hours = max(1, int(resolution_hours))
    ratios = ESFEX.representative_day_ratios(
        py_to_julia_matrix(np.asarray(demand, dtype=float)), int(num_years),
        py_to_julia_int_vector([int(o) for o in offsets]), 24 // resolution_hours,
        HOURS_STD_YEAR // resolution_hours, profiles=_julia_profiles(profiles),
        weights=py_to_julia_vector([float(w) for w in weights or []]))
    return [float(r) for r in ratios]


class MasterProblemAdapter:
    """
    Python adapter for the Julia MasterProblem optimization model.

    Handles capacity expansion decisions across the planning horizon.
    """

    # SolvedValues of the model as last solved, once asked for
    _solution: Any = None
    _solved_values = _solved_values

    def __init__(
        self,
        config: Union[ESFEXConfig, SystemConfig],
        years: List[int],
        base_year: int,
        demand: np.ndarray,
        demand_growth: float = 0.0,
        discount_rate: float = 0.05,
        max_annual_investment: Optional[float] = 1e9,
        budget_scope: str = "investment",
        target_re_penetration: float = 0.5,
        initial_re_penetration: float = 0.1,
        min_re_increment: float = 0.0,
        max_re_increment: float = 1.0,
        life_extension_cost_factor: Optional[float] = None,
        decommissioning_cost_factor: float = 0.1,
        temporal_resolution_hours: int = 24,
        representative_days_per_year: int = 12,
        min_day_separation: int = 7,
        # First step (0-based, within a year) of each representative day,
        # the same for every year; None: Julia chooses them from the
        # horizon-mean demand and renewable profiles (master_rep_day_offsets)
        rep_day_offsets: Optional[List[int]] = None,
        # Critical days (master_critical_days), modelled with the
        # representative days; the days of the year each representative day
        # and then each critical day stands for (master_day_weights); the
        # storage firm hours of the adequacy constraint (None: from the
        # data); the critical days Julia picks when rep_day_offsets is None
        critical_day_offsets: Optional[List[int]] = None,
        rep_day_weights: Optional[List[float]] = None,
        storage_firm_hours: Optional[float] = None,
        critical_days: int = 0,
        investment_resolution_hours: int = 8760,
        # TSAM parameters
        use_tsam: bool = False,
        tsam_period_start_hours: Optional[List[List[int]]] = None,
        tsam_period_weights: Optional[List[List[float]]] = None,
        # Per year, the period (1-indexed) of each day of the year: the
        # seasonal storage's day map (each period's count = its weight)
        tsam_day_period: Optional[List[List[int]]] = None,
        tsam_inter_period_linking: bool = True,
        # Periods (0-based indices) kept as they are when the renewable
        # profiles are rescaled to each year's energy: the critical days
        tsam_critical_periods: Optional[List[int]] = None,
        # Stochastic parameters
        use_stochastic: bool = False,
        stochastic_scenarios: Optional[List[dict]] = None,
        # Per-system node ranges for per-system RE constraints: (name,
        # first_bus_1indexed, num_buses, initial_re[, target_re, min_inc,
        # max_inc]); without the last three the system takes the arguments'
        system_node_ranges: Optional[List[tuple]] = None,
        # RE targets {(system_1idx, year_1idx): share} in place of
        # target_re_penetration in the last year (the runner's
        # _re_target_paths: declared years, or a myopic year's path)
        re_target_override: Optional[dict] = None,
        # Actual RE share per system (1-based order of system_node_ranges, or
        # one value) the year before the first modelled year, from which the
        # maximum annual increment is measured (myopic: last year's share)
        re_share_anchor: Optional[List[float]] = None,
        # Year the fuels block's prices are given for (the run's first
        # planning year; a myopic year's master has a later base_year)
        fuel_price_base_year: Optional[int] = None,
        # MW each transmission corridor {(i, j): MW} (0-based master buses)
        # gained in earlier myopic years, off its transference_invest_max
        transfer_built: Optional[dict] = None,
        # Years of the run planned before years[0] (myopic), in which what
        # takes years to build may have been under construction, and what each
        # of them left of max_annual_investment ($, in order)
        years_before: int = 0,
        budget_left_before: Optional[List[float]] = None,
        # Investment zones: lists of nodes (0-based, of the master's network)
        # whose candidates are decided together
        investment_zones: Optional[list] = None,
        # Config path for resolving relative file paths (availability, inflow)
        config_path: Optional[str] = None,
        # Pre-loaded availability cache (includes zone-extended profiles)
        availability_cache: Optional[Dict[str, np.ndarray]] = None,
        # Pre-loaded reservoir inflow cache {gen_key: hourly array}
        inflow_cache: Optional[Dict[str, np.ndarray]] = None,
        # Timestamp of the first data row ("DD/MM/YYYY HH:MM") for profiles
        # read from disk (Feb 29 rows are dropped by this calendar)
        date_start: Optional[str] = None,
        # Horizon hour of the first planned hour: profiles start there
        # (myopic masters plan one later year at a time)
        profile_start_hour: int = 0,
        # Master-problem solver method and Benders settings
        solver_method: str = "monolithic",
        benders_max_iterations: int = 50,
        benders_tolerance: float = 1e-4,
        # Processes for the day subproblems of Benders: 0 = automatic (CPU
        # threads, at most one per day), 1 = this process alone
        benders_processes: int = 0,
        # NPV-based retirement (system setting npv_retirement): units an
        # earlier myopic year retired [(kind, unit key, bus)], kept retired
        # here without paying their decommissioning again, and the unit
        # keys whose NPV is checked (None: every existing unit)
        retired_units: Optional[List[tuple]] = None,
        npv_unit_keys: Optional[set] = None,
        npv_horizon_end: Optional[int] = None,
        **kwargs,
    ):
        """
        Initialize the MasterProblem adapter.

        Args:
            config: ESFEX or System configuration
            years: List of simulation years
            base_year: Base year for NPV calculations
            demand: Base demand array (hours x nodes)
            demand_growth: Extra annual growth applied on top of each year's
                demand (default 0: the demand array already holds every year)
            discount_rate: Discount rate for NPV
            max_annual_investment: Maximum annual investment budget;
                ``None``: no budget (the master builds no budget row). Each $
                over it costs ``penalties.investment_budget_violation``
            budget_scope: "investment" (the budget caps each build year's
                overnight investment) or "total" (that investment plus the
                money the year spends on operation, no penalties and no
                CO2 price; ``budget_operating_cost``)
            target_re_penetration: Target RE penetration ratio of the last year
            initial_re_penetration: Initial RE penetration ratio
            min_re_increment: Minimum annual RE penetration increment
            max_re_increment: Maximum annual RE penetration increment
            re_target_override: RE targets {(system, year): share}, both
                1-based, in place of ``target_re_penetration`` in the last
                year and of the floor of ``min_re_increment`` (0: none
                that year)
            re_share_anchor: renewable generation over demand per system the
                year before the first modelled year, from which
                max_re_increment caps the growth (myopic mode: what the
                previous year achieved, ``re_demand_share_by_system``);
                None = each system's initial share
            fuel_price_base_year: year the ``fuels`` prices are given for,
                from which ``price_growth_rate`` grows them (default
                ``base_year``)
            transfer_built: MW each transmission corridor ``{(i, j): MW}``
                (0-based master buses) gained in earlier years of a myopic
                run; the master may add at most ``transference_invest_max``
                less it. None in perfect foresight
            years_before: years of the run planned before ``years[0]`` (a
                myopic year; 0 in perfect foresight). A candidate with a
                ``lead_time`` can enter service in ``years[0]`` if it is not
                longer than that, and is paid for in those years
            budget_left_before: what each of those years left of
                ``max_annual_investment`` ($, in order); None = all of it
            investment_zones: Investment zones, each a list of nodes
                (0-based, of the master's network) whose candidate
                technologies and battery technologies the master decides
                together: one build per candidate and zone, shared among
                the zone's nodes by their build limits. None or empty =
                every node decides its candidates alone
            life_extension_cost_factor: Cost factor for life extension
                (default: the system's life_extension_cost_factor)
            decommissioning_cost_factor: Cost factor for decommissioning
            temporal_resolution_hours: Hours per timestep
            investment_resolution_hours: Hours per investment period (8760=annual)
            representative_days_per_year: Number of representative days
            min_day_separation: Minimum days between representative days
            rep_day_offsets: First step of each representative day within a
                year (0-based), the same calendar days for every year
                (``master_rep_day_offsets``); None lets the Julia master
                choose them from the horizon-mean demand and its renewable
                availability profiles
            critical_day_offsets: First step of each critical day within a
                year (0-based, ``master_critical_days``), modelled with the
                representative days in every year
            rep_day_weights: Days of the year each representative day and
                then each critical day stands for (``master_day_weights``);
                None = the year shared equally by the representative days
            storage_firm_hours: Hours a battery must sustain to count as
                firm power in the capacity adequacy constraint
                (min(power, usable energy / hours)); None = from the data
            critical_days: Critical days the Julia master chooses itself
                when ``rep_day_offsets`` is None
            use_tsam: Enable TSAM clustering
            tsam_period_start_hours: Per-year list of period start hours (1-indexed)
            tsam_period_weights: Per-year list of period weights (days of the
                year each period stands for)
            tsam_day_period: Per-year list of the period (1-indexed) of each
                day of the year, in calendar order; each period's count must
                equal its weight
            tsam_inter_period_linking: Seasonal storage across the TSAM
                periods (Kotzur et al. 2018 inter-day state through
                ``tsam_day_period``)
            tsam_critical_periods: Indices (0-based) of the TSAM periods that
                are critical days, kept as they are when the renewable
                profiles are rescaled to each year's energy
                (``_tsam_energy_matched``)
            use_stochastic: Enable stochastic two-stage optimization
            stochastic_scenarios: List of scenario dicts with name/probability/multipliers
            config_path: Path to config file for resolving relative availability/inflow paths
            availability_cache: Pre-loaded hourly availability profiles {key: array},
                the ones the dispatch uses (the runner's cache)
            inflow_cache: Pre-loaded hourly reservoir inflows {gen_key: array}
            date_start: First data row's timestamp, for profiles read from disk
            profile_start_hour: Horizon hour (year index × 8760 + hour) of the
                first planned hour; every profile is rotated to start there,
                wrapping around when it is shorter, as in the dispatch
            retired_units: Units already retired by the NPV iteration of an
                earlier (myopic) year, as ``(kind, unit key, bus)`` with kind
                "generator" or "battery" and the 1-based master bus; they stay
                retired, without paying their decommissioning again
            npv_unit_keys: Generator and battery keys whose NPV the NPV
                retirement checks (default: every existing unit)
            npv_horizon_end: Last year of the planning horizon when it goes
                past ``years`` (a myopic year's master): the NPV also covers
                the unit's remaining in-service years up to it, its last
                modelled year's operation held (Julia ``extra_unit_npv``)
            **kwargs: Additional parameters (system_config: explicit SystemConfig
                override; debug_lp_dir: folder where Benders writes the master
                and subproblem LPs that fail, none when unset)
        """
        system_config_override = kwargs.pop("system_config", None)
        self.debug_lp_dir = kwargs.pop("debug_lp_dir", None)
        if isinstance(config, ESFEXConfig):
            self.esfex_config = config
            self.system_config = system_config_override or config.primary_system
        else:
            self.esfex_config = None
            self.system_config = system_config_override or config

        self._config_path = config_path
        self._availability_cache = availability_cache or {}
        self._inflow_cache = inflow_cache or {}
        self._date_start = date_start
        self._profile_start_hour = int(profile_start_hour or 0)

        self.years = years
        self.base_year = base_year
        self.demand = demand
        self.demand_growth = demand_growth
        self.discount_rate = discount_rate
        self.max_annual_investment = max_annual_investment
        self.budget_scope = budget_scope
        self.target_re_penetration = target_re_penetration
        self.initial_re_penetration = initial_re_penetration
        self.min_re_increment = min_re_increment
        self.max_re_increment = max_re_increment
        self.system_node_ranges = system_node_ranges or []
        self.re_target_override = re_target_override or {}
        self.re_share_anchor = [float(a) for a in (re_share_anchor or [])]
        self.fuel_price_base_year = int(fuel_price_base_year if fuel_price_base_year is not None
                                        else base_year)
        self.transfer_built = {(int(i), int(j)): float(v)
                               for (i, j), v in (transfer_built or {}).items()}
        self.years_before = int(years_before)
        self.budget_left_before = [float(b) for b in (budget_left_before or [])]
        self.investment_zones = [[int(n) for n in zone]
                                 for zone in (investment_zones or [])]
        self.life_extension_cost_factor = life_extension_cost_factor
        self.decommissioning_cost_factor = decommissioning_cost_factor

        # Reserve parameters for master problem operational constraints
        self.reserve_static_default_ratio = _operating_reserve(self.system_config)[0]
        self.dynamic_reserve_contribution = float(getattr(
            self.system_config, 'dynamic_reserve_contribution', 0.5))
        # Penalty values from config penalties
        penalties = getattr(self.system_config, 'penalties', None)
        if penalties is not None:
            self.loss_of_reserve_static = float(getattr(
                penalties, 'Loss_of_reserve_static',
                getattr(penalties, 'loss_of_reserve_static', 1e4)))
            self.loss_of_reserve_dynamic = float(getattr(
                penalties, 'Loss_of_reserve_dynamic',
                getattr(penalties, 'loss_of_reserve_dynamic', 1e4)))
            self.loss_of_inertia_penalty = float(getattr(
                penalties, 'Loss_of_inertia',
                getattr(penalties, 'loss_of_inertia', 1e4)))
        else:
            self.loss_of_reserve_static = 1e4
            self.loss_of_reserve_dynamic = 1e4
            self.loss_of_inertia_penalty = 1e4

        # Inertia
        self.inertia_limit = float(getattr(
            self.system_config, 'INERTIA_LIMIT',
            getattr(self.system_config, 'inertia_limit', 0.0)))

        # Life extension: the system's life_extension_cost_factor unless the
        # caller overrides it (the runner never passed it, so the config key
        # had no effect and a hard-coded 0.3 applied).
        if self.life_extension_cost_factor is None:
            self.life_extension_cost_factor = float(getattr(
                self.system_config, 'life_extension_cost_factor', 0.20))

        # CO2: same sources as the dispatch (fuels' emission factors and
        # penalties.co2_cost), so the plan sees the carbon cost it will pay.
        fuels = getattr(self.system_config, 'fuels', None) or {}
        self.fuel_co2 = {
            name: float(f.emission_factor)
            for name, f in fuels.items() if f.emission_factor > 0
        }
        self.co2_cost = float(getattr(penalties, 'co2_cost', 0.0)) if penalties is not None else 0.0

        # Transmission line data for DC power flow in master problem
        self._build_transmission_line_data()

        self.temporal_resolution_hours = temporal_resolution_hours
        self.representative_days_per_year = representative_days_per_year
        self.min_day_separation = min_day_separation
        self.rep_day_offsets = [int(o) for o in rep_day_offsets or []]
        self.critical_day_offsets = [int(o) for o in critical_day_offsets or []]
        self.rep_day_weights = [float(w) for w in rep_day_weights or []]
        self.storage_firm_hours = float(storage_firm_hours or 0.0)
        self.critical_days = int(critical_days)
        self.investment_resolution_hours = investment_resolution_hours
        self.use_tsam = use_tsam
        self.tsam_period_start_hours = tsam_period_start_hours or []
        self.tsam_period_weights = tsam_period_weights or []
        self.tsam_day_period = tsam_day_period or []
        self.tsam_inter_period_linking = tsam_inter_period_linking
        self.tsam_critical_periods = list(tsam_critical_periods or [])
        self.use_stochastic = use_stochastic
        self.stochastic_scenarios = stochastic_scenarios or []
        self.kwargs = kwargs

        # Master-problem solver method ("monolithic" | "benders") and settings.
        self.solver_method = str(solver_method or "monolithic").lower()
        self.benders_max_iterations = int(benders_max_iterations)
        self.benders_tolerance = float(benders_tolerance)
        self.benders_processes = int(benders_processes)

        self._jl_model = None
        self._jl_vars = None
        self._jl_input = None
        self._jl_scenarios = None
        # Benders state (populated only when solver_method == "benders")
        self._benders_result = None
        self._benders_solution = None
        self._use_rep_days = True

        # NPV-based retirement: settings of the system, the units earlier
        # years retired, and the ones this master retires
        # (npv_retirements: dicts, see _solve_npv_retirement)
        sc = self.system_config
        self.npv_retirement = bool(getattr(sc, 'npv_retirement', False))
        self.npv_max_iterations = int(getattr(sc, 'npv_retirement_max_iterations', 5))
        self.npv_threshold = float(getattr(sc, 'npv_retirement_threshold', 0.0))
        self._retired_carried = list(retired_units or [])
        self._npv_unit_keys = set(npv_unit_keys) if npv_unit_keys is not None else None
        self.npv_extra_years = (max(0, int(npv_horizon_end) - int(years[-1]))
                                if npv_horizon_end is not None and years else 0)
        self.npv_retirements: List[Dict[str, Any]] = []
        self._last_status = ""
        # Index in the system's list of each converter the master models
        # ("acdc" / "freq"), set by _create_input (master_converter_index)
        self._master_converters: Dict[str, List[int]] = {}

        # Get solver config
        self._solver = _master_solver(self.esfex_config) or SolverConfig()

        logger.debug(f"MasterProblemAdapter initialized: {len(years)} years, base_year={base_year}")

    def _build_transmission_line_data(self):
        """Extract transmission line data from network config for DC power flow."""
        self.transmission_lines = []
        self.transmission_reactances = []
        self.transmission_capacities = []
        self.transmission_resistances = []

        network = self.system_config.network if hasattr(self.system_config, 'network') else None
        if network is None:
            return

        # Try per-line data first (transmission_lines_geo or transmission_lines)
        tl_data = getattr(network, 'transmission_lines', None)
        if tl_data and hasattr(tl_data, '__iter__'):
            for line in tl_data:
                from_bus = getattr(line, 'from_bus', None)
                to_bus = getattr(line, 'to_bus', None)
                if from_bus is not None and to_bus is not None:
                    reactance = float(getattr(line, 'reactance_pu',
                        getattr(line, 'reactance', 0.05)))
                    resistance = float(getattr(line, 'resistance_pu',
                        getattr(line, 'resistance', reactance * 0.1)))
                    capacity = float(getattr(line, 'capacity_mw',
                        getattr(line, 'capacity', 100.0)))
                    # Julia is 1-indexed
                    self.transmission_lines.append(
                        (int(from_bus) + 1, int(to_bus) + 1))
                    self.transmission_reactances.append(reactance)
                    self.transmission_resistances.append(resistance)
                    self.transmission_capacities.append(capacity)

        # Fallback: build from adjacency matrix
        if not self.transmission_lines:
            connections = getattr(network, 'connections', None)
            if connections is not None:
                if isinstance(connections, np.ndarray):
                    n = connections.shape[0]
                    for i in range(n):
                        for j in range(i + 1, n):
                            if connections[i, j] > 0:
                                # Julia is 1-indexed
                                self.transmission_lines.append((i + 1, j + 1))
                                impedance = getattr(network, 'impedance_pu', None)
                                if impedance is not None and isinstance(impedance, np.ndarray):
                                    x = float(impedance[i, j]) if impedance[i, j] > 0 else 0.05
                                    self.transmission_reactances.append(x)
                                    self.transmission_resistances.append(x * 0.1)
                                else:
                                    self.transmission_reactances.append(0.05)
                                    self.transmission_resistances.append(0.005)
                                self.transmission_capacities.append(float(connections[i, j]))

    def _build_jl_system_node_ranges(self, jl: Any) -> Any:
        """Convert system_node_ranges to Julia Vector{SystemNodeRange}: each
        system's buses, initial RE share and own RE policy (target of the
        last year, least and most yearly increment), NaN (the arguments'
        value) when a range has only the first four entries, and the nodes
        of its development zones, which come after every system's."""
        ESFEX = get_esfex_module()
        jl_ranges = jl_once(jl, "Vector{SystemNodeRange}")()
        from esfex.bridge.converters import node_bus_mapping_required

        buses = getattr(self.system_config, "buses", None) or []
        on_buses = node_bus_mapping_required(buses, self.system_config.num_nodes)
        for rng in self.system_node_ranges:
            name, first_bus, num_buses, initial_re = rng[:4]
            if on_buses:
                # The range names the system's nodes: its buses, which the
                # merge keeps together
                own = [i for i, b in enumerate(buses)
                       if first_bus <= b.parent_node + 1 < first_bus + num_buses]
                if own != list(range(own[0], own[0] + len(own))):
                    raise ValueError(f"The buses of system {name} are not together.")
                first_bus, num_buses = own[0] + 1, len(own)
            policy = [float(v) for v in rng[4:7]] or [float("nan")] * 3
            extra = list(rng[7]) if len(rng) > 7 else []
            if on_buses:
                extra = [i + 1 for i, b in enumerate(buses) if b.parent_node + 1 in extra]
            jl_once(jl, "push!")(jl_ranges, ESFEX.SystemNodeRange(
                str(name), int(first_bus), int(num_buses), float(initial_re), *policy,
                py_to_julia_int_vector(extra)))
        return jl_ranges

    def _build_jl_transmission_lines(self, jl: Any) -> Any:
        """Convert transmission_lines list of (int,int) tuples to Julia Vector{Tuple{Int64,Int64}}."""
        if not self.transmission_lines:
            return jl_once(jl, "Vector{Tuple{Int64,Int64}}")()
        pairs_str = ", ".join(f"({f}, {t})" for f, t in self.transmission_lines)
        return jl.seval(f"Tuple{{Int64,Int64}}[{pairs_str}]")

    def _master_profile(self, cache: Dict[str, np.ndarray], key: str,
                        file_name: Optional[str], num_nodes: int, loader,
                        required: bool = True) -> Optional[np.ndarray]:
        """Hourly profile of one unit for the master, at its resolution.

        Takes the dispatch's preloaded profile (``cache[key]``) when it has
        one with ``num_nodes`` columns, else reads ``file_name`` with
        ``loader`` and the run's ``date_start`` (so Feb 29 is dropped by the
        data's calendar, as in the dispatch). A missing file gives None when
        not ``required``. The profile is rotated to start at
        ``profile_start_hour`` (wrapping around) and averaged to the master's
        resolution.
        """
        prof = cache.get(key)
        if prof is not None and (np.ndim(prof) != 2 or np.shape(prof)[1] != num_nodes):
            prof = None
        if prof is None:
            if not file_name:
                return None
            from pathlib import Path
            config_dir = Path(self._config_path).parent if self._config_path else Path('.')
            path = config_dir / file_name
            if not path.exists():
                path = Path(file_name)
            if not required and not path.exists():
                return None
            prof = loader(path, temporal_resolution_hours=1, num_nodes=num_nodes,
                          date_start=self._date_start)
        prof = np.asarray(prof, dtype=float)
        if self._profile_start_hour and len(prof) > 0:
            shift = -(self._profile_start_hour % len(prof))
            prof = columnwise(prof, lambda p: np.roll(p, shift, axis=0))
        if self.temporal_resolution_hours > 1:
            prof = aggregate_to_resolution(prof, target_hours=self.temporal_resolution_hours)
        return prof

    def _tsam_energy_matched(self, key: str, profile: Optional[np.ndarray]) -> Optional[np.ndarray]:
        """Renewable availability *profile* (the master's, ``_master_profile``)
        with its TSAM periods rescaled so that, in each modelled year, the
        periods' weighted energy is the year's (``rescale_profile_periods``:
        shape kept, capped at full availability, the critical periods
        ``tsam_critical_periods`` kept as they are). Only the rows of the
        periods change. Unchanged without TSAM periods."""
        if profile is None or not self.use_tsam or not self.tsam_period_start_hours:
            return profile
        from esfex.models.tsam import rescale_profile_periods

        res = max(1, int(self.temporal_resolution_hours))
        steps = HOURS_STD_YEAR // res
        years = []
        for starts, weights in zip(self.tsam_period_start_hours, self.tsam_period_weights):
            if not starts:
                continue
            # 1-based steps of the master's horizon; the year's first row
            first = (min(starts) - 1) // steps * steps
            years.append((first, [s - 1 - first for s in starts], list(weights)))
        ratios = np.full((len(years), 1), np.nan)

        def rescaled(p: np.ndarray) -> np.ndarray:
            nonlocal ratios
            out, ratios = rescale_profile_periods(p, years, 24 // res, steps,
                                                  self.tsam_critical_periods)
            return out

        out = columnwise(np.asarray(profile, dtype=float), rescaled)
        if np.isfinite(ratios).any():
            logger.debug("TSAM periods of %s rescaled to the year's energy: weighted mean / "
                         "annual mean %.4f to %.4f", key, float(np.nanmin(ratios)),
                         float(np.nanmax(ratios)))
        return out

    def _create_input(self) -> Any:
        """Create the Julia MasterProblemInput struct."""
        ESFEX = get_esfex_module()
        jl = get_julia()

        sys = self.system_config
        # Get num_nodes from NodeConfig or calculate from connections matrix
        import math
        num_nodes = sys.nodes.num_nodes or int(math.sqrt(len(sys.nodes.nodes_connections)))

        # ── Optional internal network reduction ──
        self._reduction_map = None
        if (self.esfex_config is not None
                and getattr(self.esfex_config, "network_reduction", None) is not None
                and self.esfex_config.network_reduction.enabled
                and sys.buses):
            from esfex.topology import reduce_network
            import time as _t
            t0 = _t.perf_counter()
            kron_flag = bool(getattr(
                self.esfex_config.network_reduction, "kron_deg3", False
            ))
            reduced_sys, self._reduction_map = reduce_network(
                sys, kron_deg3=kron_flag,
            )
            t_reduce = _t.perf_counter() - t0
            logger.info(
                f"⏱ Master network reduction: {t_reduce:.2f}s — "
                f"{self._reduction_map.summary()}"
            )
            sys = reduced_sys


        # Build bus_to_node mapping for per-node → per-bus expansion
        from esfex.config.schema import BusConfig
        from esfex.bridge.converters import node_bus_mapping_required
        buses = sys.buses or [
            BusConfig(bus_id=f"bus_{i}", parent_node=i, demand_fraction=1.0)
            for i in range(num_nodes)
        ]
        bus_to_node_0idx = [b.parent_node for b in buses]
        num_buses = len(buses)
        need_expansion = node_bus_mapping_required(buses, num_nodes)
        b2n_arg = bus_to_node_0idx if need_expansion else None

        # Resolve per-(unit, node) physical bus mapping (endpoint /
        # bus_index).  See _resolve_element_bus_mapping.
        gen_bus_per_node, bat_bus_per_node = _resolve_element_bus_mapping(sys)

        # Life extension is priced at invest_cost; units without one take it
        # from their candidate technology (life_extension_invest_costs).
        ext_gen_costs, ext_bat_costs = life_extension_invest_costs(sys)
        # The units the master may keep past their lifetime, in the order
        # they are pushed below
        gen_extendable, bat_extendable = life_extension_allowed(sys)

        # Convert generators with availability profiles
        gen_order = []  # (key, python_config) in Julia push order
        jl_generators = jl_once(jl, "Vector{GeneratorConfig}")()
        for key, gen in sys.generators.items():
            if key in ext_gen_costs:
                gen = gen.model_copy(update={"invest_cost": ext_gen_costs[key]})
            # Availability: the dispatch's profile (runner cache) when there
            # is one, else read from disk with the same calendar.
            availability = self._master_profile(
                self._availability_cache, key, getattr(gen, 'availability_file', None),
                num_nodes, load_availability_profile)
            if gen.type == "Renewable":
                availability = self._tsam_energy_matched(key, availability)
            if availability is not None:
                logger.debug(f"Availability for {gen.name}: shape={availability.shape}")

            gen_to_convert = gen

            # Reservoir inflow (MW-eq, not clipped), same sources as above
            inflow = self._master_profile(
                self._inflow_cache, key, getattr(gen, 'reservoir_inflow_file', None),
                num_nodes, load_inflow_profile, required=False)
            if inflow is not None:
                logger.debug(f"Inflow for {gen.name}: shape={inflow.shape}")

            gen_bus_map = gen_bus_per_node.get(key)
            jl_gen = convert_generator_config(gen_to_convert, availability, inflow,
                                               bus_to_node=b2n_arg,
                                               bus_per_node=gen_bus_map)
            jl_once(jl, "push!")(jl_generators, jl_gen)
            gen_order.append((key, gen_to_convert))

        # Convert batteries
        bat_order = []  # (key, python_config) in Julia push order
        jl_batteries = jl_once(jl, "Vector{BatteryConfig}")()
        for key, bat in sys.batteries.items():
            if key in ext_bat_costs:
                bat = bat.model_copy(update={"invest_cost": ext_bat_costs[key]})
            bat_bus_map = bat_bus_per_node.get(key)
            bat_avail = self._master_profile(
                self._availability_cache, battery_availability_key(key),
                bat.availability_file, num_nodes, load_availability_profile)
            jl_bat = convert_battery_config(bat, bus_to_node=b2n_arg,
                                             bus_per_node=bat_bus_map,
                                             availability=bat_avail)
            jl_once(jl, "push!")(jl_batteries, jl_bat)
            bat_order.append((key, bat))

        # Convert technologies (investment candidates)
        tech_order = []  # (key, python_config) in Julia push order
        jl_technologies = jl_once(jl, "Vector{TechnologyConfig}")()
        for key, tech in sys.technologies.items():
            # Use cached availability if available, otherwise load from disk
            tech_availability = self._master_profile(
                self._availability_cache, key, tech.availability_file,
                num_nodes, load_availability_profile)
            if tech.type == "Renewable":
                tech_availability = self._tsam_energy_matched(key, tech_availability)
            if tech_availability is not None:
                logger.debug(f"Availability for tech {tech.name}: shape={tech_availability.shape}")
            jl_tech = convert_technology_config(tech, tech_availability, bus_to_node=b2n_arg)
            jl_once(jl, "push!")(jl_technologies, jl_tech)
            tech_order.append((key, tech))

        # Convert battery technologies (investment candidates)
        jl_battery_technologies = jl_once(jl, "Vector{BatteryTechnologyConfig}")()
        for key, bat_tech in sys.battery_technologies.items():
            bt_avail = self._master_profile(
                self._availability_cache, battery_technology_availability_key(key),
                bat_tech.availability_file, num_nodes, load_availability_profile)
            jl_bat_tech = convert_battery_technology_config(bat_tech, bus_to_node=b2n_arg,
                                                            availability=bt_avail)
            jl_once(jl, "push!")(jl_battery_technologies, jl_bat_tech)

        # Build cost curve dicts for generators, technologies, and batteries
        jl_gen_cost_curves = build_gen_cost_curves_dict(
            gen_order, [], num_buses,
            bus_to_node=bus_to_node_0idx if need_expansion else None,
            gen_bus_per_node=gen_bus_per_node,
        )
        jl_bat_cost_curves = build_bat_cost_curves_dict(
            bat_order, num_buses,
            bus_to_node=bus_to_node_0idx if need_expansion else None,
            bat_bus_per_node=bat_bus_per_node,
        )
        # Technologies use the same fuel_cost_curve attribute; the master may
        # build them at any bus of a node, so each bus gets the node's curve
        jl_tech_cost_curves = build_gen_cost_curves_dict(
            tech_order, [], num_buses,
            bus_to_node=bus_to_node_0idx if need_expansion else None,
            all_buses_of_node=True,
        )

        # Convert network (pass per-line data + transformers + buses), with
        # the converters the master models
        convs = {kind: getattr(sys, f"{kind}_converters", None) or []
                 for kind in ("acdc", "freq")}
        self._master_converters = {kind: master_converter_index(c) for kind, c in convs.items()}
        left_out = [c.name for kind, c_list in convs.items() for k, c in enumerate(c_list)
                    if k not in self._master_converters[kind]]
        if left_out:
            logger.info("Master: %d converter(s) with both ends on one bus left out: %s", len(left_out), ", ".join(left_out))
        jl_network = convert_network_config(
            sys.nodes, sys.dc_power_flow, sys.fuel_transport_distances,
            transmission_lines_geo=sys.transmission_lines_geo or None,
            transformers=sys.transformers or None,
            acdc_converters=[convs["acdc"][k] for k in self._master_converters["acdc"]] or None,
            freq_converters=[convs["freq"][k] for k in self._master_converters["freq"]] or None,
            buses=sys.buses or None,
            s_base_mva=system_s_base(sys),
            interfaces=sys.transmission_interfaces,
        )

        # Convert years to Julia vector
        jl_years = py_to_julia_int_vector(self.years)

        # Read penalties from config (not hardcoded)
        penalties = sys.penalties
        loss_of_load_penalty = float(penalties.loss_of_load)  # $/MWh
        fre_penetration_loss_penalty = float(penalties.fre_penetration_loss)  # $/MWh
        budget_slack_penalty = float(penalties.investment_budget_violation)  # $/$
        max_curtailment_ratio = float(getattr(penalties, 'max_curtailment_ratio', 0.05))  # fraction (no scaling)
        curtailment_cost = float(getattr(penalties, 'curtailment_cost', 20.0))  # $/MWh

        # Build sectoral demand for master problem (M2)
        jl_sectoral = jl_once(jl, "Dict{String, Matrix{Float64}}")()
        sectoral_demand = self.kwargs.get('sectoral_demand', {})
        if sectoral_demand:
            for sector_name, sector_arr in sectoral_demand.items():
                jl_sectoral[sector_name] = py_to_julia_matrix(sector_arr)

        jl_sectoral_criticality = jl_once(jl, "Dict{String, Float64}")()
        sectoral_criticality = self.kwargs.get('sectoral_criticality', {})
        if sectoral_criticality:
            for sector_name, crit_val in sectoral_criticality.items():
                jl_sectoral_criticality[sector_name] = float(crit_val)

        # Fuel balance, fuel infrastructure and electrolyzers (#89)
        jl_fuel = self._create_fuel_input(
            jl, ESFEX, sys, gen_order, tech_order, num_nodes,
            b2n_arg, bus_to_node_0idx)

        # Scheduled outages of the existing generators and batteries on the
        # master's steps (horizon hours from profile_start_hour), as the
        # dispatch folds them into availability
        jl_gen_outages, jl_bat_outages = self._outage_factors(jl, sys, gen_order, bat_order)

        load_solver_package(self._solver.name)

        # Create input struct using keyword constructor
        jl_input = ESFEX.MasterProblemInput(
            years=jl_years,
            base_year=self.base_year,
            system_name=sys.name,
            network=jl_network,
            generators=jl_generators,
            batteries=jl_batteries,
            technologies=jl_technologies,
            battery_technologies=jl_battery_technologies,
            base_demand=py_to_julia_matrix(self.demand),
            demand_growth=self.demand_growth,
            discount_rate=self.discount_rate,
            # No budget (None): Inf, which builds no row (Julia has_budget)
            max_annual_investment=(float("inf") if self.max_annual_investment is None
                                   else float(self.max_annual_investment)),
            budget_total=self.budget_scope == "total",
            budget_slack_penalty=budget_slack_penalty,
            target_re_penetration=self.target_re_penetration,
            initial_re_penetration=self.initial_re_penetration,
            min_re_increment=self.min_re_increment,
            max_re_increment=self.max_re_increment,
            system_node_ranges=self._build_jl_system_node_ranges(jl),
            loss_of_load_penalty=loss_of_load_penalty,
            fre_penetration_loss_penalty=fre_penetration_loss_penalty,
            max_curtailment_ratio=max_curtailment_ratio,
            curtailment_cost=curtailment_cost,
            temporal_resolution_hours=self.temporal_resolution_hours,
            representative_days_per_year=self.representative_days_per_year,
            min_day_separation=self.min_day_separation,
            rep_day_offsets=(jl_once(jl, "Vector{Int}")() if not self.rep_day_offsets else
                             jl_once(jl, "Vector{Int}")(self.rep_day_offsets)),
            critical_days=self.critical_days,
            critical_day_offsets=py_to_julia_int_vector(self.critical_day_offsets),
            rep_day_weights=py_to_julia_vector(self.rep_day_weights),
            storage_firm_hours=self.storage_firm_hours,
            investment_resolution_hours=self.investment_resolution_hours,
            use_tsam=self.use_tsam,
            tsam_period_start_hours=_py_nested_list_to_julia_vec_vec(jl, self.tsam_period_start_hours, "Int"),
            tsam_period_weights=_py_nested_list_to_julia_vec_vec(jl, self.tsam_period_weights, "Float64"),
            tsam_day_period=_py_nested_list_to_julia_vec_vec(jl, self.tsam_day_period, "Int"),
            tsam_inter_period_linking=self.tsam_inter_period_linking,
            extendable_generators=jl_once(jl, "Vector{Bool}")(gen_extendable),
            extendable_batteries=jl_once(jl, "Vector{Bool}")(bat_extendable),
            life_extension_cost_factor=self.life_extension_cost_factor,
            decommissioning_cost_factor=self.decommissioning_cost_factor,
            sectoral_demand=jl_sectoral,
            sectoral_criticality=jl_sectoral_criticality,
            # Configurable parameters (previously hardcoded)
            reserve_margin=float(getattr(sys, 'reserve_margin', 1.15)),
            planning_reserve=bool(getattr(sys, 'planning_reserve', False)),
            npv_annual_return_rate=float(getattr(sys, 'npv_annual_return_rate', 0.15)),
            base_lcoe=float(getattr(sys, 'base_lcoe', 93.0)),
            solver_name=self._solver.name,
            threads=self._solver.threads,
            time_limit=float(self._solver.time_limit),
            gap=self._solver.gap,
            verbose=self._solver.verbose,
            solver_options=_solver_options_to_julia(self._solver_options, self._solver.name),
            method_fallback=_solver_options_to_julia(
                master_method_fallback(self.esfex_config, self.solver_method),
                self._solver.name),
            # Reserve, inertia, CO2 parameters for operational constraints
            reserve_static_default_ratio=self.reserve_static_default_ratio,
            reserve_static_requirement=_build_reserve_requirement_dict(
                _operating_reserve(self.system_config)[1]),
            reserve_dynamic_requirement=_build_reserve_requirement_dict(
                _operating_reserve(self.system_config)[2]),
            reserve_duration=_build_reserve_duration_dict(self.system_config),
            dynamic_reserve_contribution=self.dynamic_reserve_contribution,
            loss_of_reserve_static=self.loss_of_reserve_static,
            loss_of_reserve_dynamic=self.loss_of_reserve_dynamic,
            inertia_limit=self.inertia_limit,
            loss_of_inertia_penalty=self.loss_of_inertia_penalty,
            fuel_co2=jl_once(jl, "Dict{String, Float64}")(self.fuel_co2) if self.fuel_co2 else jl_once(jl, "Dict{String, Float64}")(),
            co2_cost=self.co2_cost,
            # Transmission line data for DC power flow
            transmission_lines=self._build_jl_transmission_lines(jl),
            transmission_reactances=py_to_julia_vector(self.transmission_reactances) if self.transmission_reactances else jl_once(jl, "Vector{Float64}")(),
            transmission_capacities=py_to_julia_vector(self.transmission_capacities) if self.transmission_capacities else jl_once(jl, "Vector{Float64}")(),
            # Transmission loss model
            transmission_resistances=py_to_julia_vector(self.transmission_resistances) if self.transmission_resistances else jl_once(jl, "Vector{Float64}")(),
            loss_model=self.system_config.dc_power_flow.loss_model,
            pwl_loss_tolerance_mw=float(self.system_config.dc_power_flow.pwl_loss_tolerance_mw),
            # Bidding/offer curves (PWL cost decomposition)
            gen_cost_curves=jl_gen_cost_curves,
            bat_cost_curves=jl_bat_cost_curves,
            tech_cost_curves=jl_tech_cost_curves,
            re_target_override=jl.seval(
                "Dict{Tuple{Int,Int}, Float64}(" + ", ".join(
                    f"({int(s)}, {int(y)}) => {float(v)!r}"
                    for (s, y), v in self.re_target_override.items()) + ")"),
            re_share_anchor=(py_to_julia_vector(self.re_share_anchor)
                             if self.re_share_anchor else jl_once(jl, "Vector{Float64}")()),
            # CO2 budgets and start-ups, as in the dispatch (link flow costs
            # ride on the network's lines, `flow_cost`)
            co2_budget_groups=_master_co2_budget_groups(sys, ESFEX),
            unit_commitment=self._dispatch_commits_units(),
            primary_energy=jl_fuel,
            gen_outage_factors=jl_gen_outages,
            bat_outage_factors=jl_bat_outages,
            # Each fuel's price growth: the master grows the fuel_cost of the
            # units burning it per year (year_master_input), as the dispatch
            fuel_price_growth=_fuel_price_growth(sys),
            node_data=_node_data(sys.own_values()),
            fuel_price_base_year=self.fuel_price_base_year,
            transfer_built=jl.seval(
                "Dict{Tuple{Int,Int}, Float64}(" + ", ".join(
                    f"({i + 1}, {j + 1}) => {v!r}"
                    for (i, j), v in self.transfer_built.items()) + ")"),
            years_before=self.years_before,
            budget_left_before=(py_to_julia_vector(self.budget_left_before)
                                if self.budget_left_before else jl_once(jl, "Vector{Float64}")()),
            investment_zones=_py_nested_list_to_julia_vec_vec(
                jl, [[n + 1 for n in zone] for zone in self.investment_zones], "Int"),
        )

        return jl_input

    def _outage_factors(self, jl, sys, gen_order, bat_order):
        """The system's ``outage_schedule`` windows of its generators (per
        node) and batteries (whole unit) as Julia ``gen_outage_factors`` and
        ``bat_outage_factors``: an availability factor per master step over
        the planned years, from horizon hour ``profile_start_hour``
        (:func:`unit_outage_factors`, the dispatch's
        :func:`compile_outage_factor`)."""
        res = max(1, int(self.temporal_resolution_hours))
        steps = len(self.years) * (HOURS_STD_YEAR // res)
        sched = getattr(sys, "outage_schedule", None) or []
        put = jl_once(jl, "(d, u, n, v) -> (d[(Int(u), Int(n))] = Vector{Float64}(v); nothing)")
        out = []
        for kind, order, by_node in (("generator", gen_order, True),
                                     ("battery", bat_order, False)):
            d = jl_once(jl, "Dict{Tuple{Int,Int}, Vector{Float64}}")()
            factors = unit_outage_factors(sched, kind, [k for k, _ in order],
                                          self._profile_start_hour, steps, res, by_node)
            for (u, n), f in factors.items():
                put(d, u, n, py_to_julia_vector(f))
            if factors:
                logger.debug("Master: scheduled outages on %d %s(s)", len({u for u, _ in factors}), kind)
            out.append(d)
        return out[0], out[1]

    def _dispatch_commits_units(self) -> bool:
        """Whether the dispatch of this development run commits units
        (``master_problem.use_uc_in_dispatch``): the master then models
        start-ups."""
        cfg = self.esfex_config
        mp = getattr(cfg, 'master_problem', None) if cfg is not None else None
        return bool(getattr(mp, 'use_uc_in_dispatch', False))

    def investment_constraint_specs(self) -> list[dict]:
        """The user constraints (``custom_constraints``) that target the
        investment model, resolved: technology names to 1-based technology
        indices, year values to year indices."""
        def positions(items):
            return {k: i for i, k in enumerate(items or (), 1)}

        return resolve_investment_constraints(
            getattr(self.system_config, "custom_constraints", None),
            positions(self.system_config.technologies),
            positions(self.system_config.battery_technologies),
            positions(self.years),
        )

    def investment_custom_constraints(self) -> Any:
        """``investment_constraint_specs`` as the Julia value
        ``create_master_problem`` takes (``nothing`` without any)."""
        specs = self.investment_constraint_specs()
        jl = get_julia()
        return _custom_constraints_to_julia(specs, jl) if specs else jl_once(jl, "nothing")

    @property
    def _solver_options(self) -> dict:
        """The solver options of the method the master is solved with."""
        return master_solver_options(self.esfex_config, self.solver_method)

    def solve_monolithic_instead(self, unsupported: list[str]) -> None:
        """Solve the monolithic master when the run asked for Benders and
        uses something Benders does not model (``unsupported``, how each is
        said in the warning). The solver options are then the monolithic
        master's (:func:`master_solver_options`)."""
        if self.solver_method != "benders" or not unsupported:
            return
        logger.warning(
            "Benders decomposition does not support "
            f"{' or '.join(unsupported)}; solving the monolithic master "
            "problem instead."
        )
        self.solver_method = "monolithic"

    def build_model(self, use_representative_days: bool = True):
        """
        Build the master problem model.

        Args:
            use_representative_days: Whether to use representative days for operations
        """
        ESFEX = get_esfex_module()

        logger.debug("Building Julia MasterProblem model...")

        self._use_rep_days = use_representative_days
        inv_specs = self.investment_constraint_specs()

        if self.solver_method == "benders":
            # The Benders master has neither TSAM periods, user constraints
            # nor the year's operating cost (for budget_scope: total): solve
            # the monolithic master instead of dropping them. Before the
            # input is made: it carries the solver options of the method
            unsupported = []
            if self.use_tsam:
                unsupported.append("TSAM periods (use_tsam)")
            if inv_specs:
                unsupported.append("user investment constraints (custom_constraints)")
            if self.budget_scope == "total" and self.max_annual_investment is not None:
                unsupported.append("an investment-and-operation budget (budget_scope: total)")
            self.solve_monolithic_instead(unsupported)

        self._jl_input = self._with_npv_retirements(self._create_input())
        self._solution = None
        jl = get_julia()

        if self.solver_method == "benders":
            # Benders builds its own investment master and day subproblems
            # internally during solve(); here we only need the input ready.
            if self.use_stochastic and self.stochastic_scenarios:
                logger.warning(
                    "Stochastic scenarios are not supported with Benders "
                    "decomposition; the master is solved deterministically. "
                    "Use solver_method: monolithic for the stochastic master."
                )
            logger.debug(
                "MasterProblem will be solved by Benders decomposition "
                f"(max_iter={self.benders_max_iterations}, "
                f"tol={self.benders_tolerance})"
            )
            return

        if self.use_stochastic and self.stochastic_scenarios:
            jl_scenarios = self._build_julia_scenarios()
            jl_stochastic_input = ESFEX.StochasticMasterInput(
                self._jl_input,
                jl_scenarios,
                True,
            )
            custom = _custom_constraints_to_julia(inv_specs, jl) if inv_specs else None
            (self._jl_model, self._jl_vars,
             _, self._jl_scenarios) = (
                ESFEX.create_stochastic_master_problem(
                    jl_stochastic_input, custom_constraints=custom)
            )
            logger.debug(
                f"Stochastic MasterProblem built with "
                f"{len(self.stochastic_scenarios)} scenarios"
            )
        else:
            if inv_specs:
                self._jl_model, self._jl_vars, _ = (
                    ESFEX.create_master_problem(
                        self._jl_input,
                        use_representative_days=use_representative_days,
                        custom_constraints=_custom_constraints_to_julia(inv_specs, jl),
                    )
                )
            else:
                self._jl_model, self._jl_vars, _ = (
                    ESFEX.create_master_problem(
                        self._jl_input,
                        use_representative_days=use_representative_days,
                    )
                )

        logger.debug("MasterProblem model built successfully")

    # ── Fuel block of the master (#89) ──────────────────────────────────────

    def _create_fuel_input(self, jl, ESFEX, sys, gen_order, tech_order, num_nodes,
                           b2n_arg, bus_to_node_0idx):
        """Julia ``MasterFuelInput`` from the ``primary_energy`` keyword
        (``Orchestrator._master_fuel_kwargs``), or ``nothing`` without it.

        The fuel data go through ``PrimaryEnergyAdapter`` exactly as for a
        dispatch window. Its generator list is the master's generators and
        then its candidate technologies, so technology ``tc`` is fuel-map key
        ``len(generators) + tc`` (as the dispatch's virtual generators).
        The window spans the horizon, so scheduled fuel-source outages are
        placed by their absolute hours."""
        self._fuel_elz_keys = []
        self._fuel_bus_to_node = None
        pe_kw = self.kwargs.get('primary_energy')
        if not pe_kw:
            return jl_once(jl, "nothing")
        pe_kw = dict(pe_kw)
        base_year = int(pe_kw.pop('base_year', self.base_year))
        last_year = int(pe_kw.pop('last_year', self.years[-1]))
        res_h = max(1, int(self.temporal_resolution_hours))
        gen_list = []
        for key, unit in list(gen_order) + list(tech_order):
            d = unit.model_dump() if hasattr(unit, 'model_dump') else dict(unit.__dict__)
            d['name'] = key
            gen_list.append(d)
        pe = PrimaryEnergyAdapter(
            year=base_year, base_year=base_year,
            hours=(last_year - base_year + 1) * HOURS_STD_YEAR // res_h,
            num_nodes=num_nodes, generators=gen_list,
            primary_energy_resolution=max(1, 24 // res_h),
            mode="master", step_hours=res_h, year_hour_offset=0,
            **pe_kw)
        jl_pe = pe._create_julia_input()

        # Electrolyzers per bus, mapped like the dispatch's (capacity at the
        # node's first bus, properties copied to its buses)
        def _elz(values, mode="property"):
            values = [float(v) for v in values]
            if b2n_arg is None:
                return values
            return expand_node_to_bus_array(values, b2n_arg, mode=mode)

        jl_elz = jl_once(jl, "Vector{ElectrolyzerConfig}")()
        for key, e in (getattr(sys, 'electrolyzers', None) or {}).items():
            jl_once(jl, "push!")(jl_elz, ESFEX.ElectrolyzerConfig(
                py_to_julia_vector(_elz(e.rated_power, "capacity")),
                py_to_julia_vector(_elz(e.eff_at_rated)),
                py_to_julia_vector(_elz(e.eff_at_min)),
                float(e.energy_per_kg_h2),
                py_to_julia_vector(_elz(e.ramp_up)),
                py_to_julia_vector(_elz(e.ramp_down)),
                py_to_julia_vector(_elz(e.invest_cost)),
                py_to_julia_vector(_elz(e.invest_max_power, "capacity")),
                py_to_julia_vector(_elz(e.fixed_cost)),
                py_to_julia_vector(_elz(e.variable_cost)),
                float(e.water_cost),
                py_to_julia_vector(_elz(e.life_time)),
                int(e.lead_time),
            ))
            self._fuel_elz_keys.append(key)
        self._fuel_bus_to_node = bus_to_node_0idx if b2n_arg is not None else None
        self._fuel_num_nodes = num_nodes
        return ESFEX.MasterFuelInput(jl_pe, jl_elz)

    def fuel_capacities_by_year(self, result: Dict[str, Any]) -> Dict[int, Dict[str, Any]]:
        """Fuel capacity the master built and that is in service in each
        year, for the dispatch: {year index (1-based): {"storage": {fuel:
        {node: capacity}}, "transport": {fuel: {route: capacity}},
        "electrolyzer": {key: [MW per node]}}}, 0-based nodes and routes."""
        fi = (result or {}).get('fuel_investment') or {}
        out: Dict[int, Dict[str, Any]] = {}
        for kind, src in (("storage", "storage_capacity"), ("transport", "transport_capacity")):
            for y_idx, by_fuel in (fi.get(src) or {}).items():
                tgt = out.setdefault(int(y_idx), {}).setdefault(kind, {})
                for fuel, arr in by_fuel.items():
                    vals = {i: float(v) for i, v in enumerate(arr) if v > 1e-9}
                    if vals:
                        tgt[str(fuel)] = vals
        b2n = getattr(self, '_fuel_bus_to_node', None)
        keys = getattr(self, '_fuel_elz_keys', [])
        n_nodes = getattr(self, '_fuel_num_nodes', 0)
        for y_idx, by_elz in (fi.get('electrolyzer_capacity') or {}).items():
            tgt = out.setdefault(int(y_idx), {}).setdefault('electrolyzer', {})
            for e, per_bus in by_elz.items():
                if not 1 <= int(e) <= len(keys) or not any(v > 1e-9 for v in per_bus):
                    continue
                per_node = [0.0] * max(n_nodes, len(per_bus) if b2n is None else 0)
                for b, v in enumerate(per_bus):
                    n = b if b2n is None else b2n[b]
                    per_node[n] += float(v)
                tgt[keys[int(e) - 1]] = per_node
        return out

    def _build_julia_scenarios(self):
        """Convert Python scenario dicts to Julia Vector{Scenario}."""
        from esfex.bridge.converters import convert_scenario

        jl = get_julia()
        ESFEX = get_esfex_module()

        jl_scenarios = jl_once(jl, "Vector{ESFEX.Scenario}")()
        for sc_dict in self.stochastic_scenarios:
            jl_sc = convert_scenario(sc_dict)
            jl_once(jl, "push!")(jl_scenarios, jl_sc)

        return jl_scenarios

    def write_lp(self, filepath: str) -> None:
        """
        Export the model to LP format for debugging.

        The file holds every row. A master is built without the limits of
        its existing AC branches and without the stored energy behind its
        batteries' reserve, which a solve writes where its solution passes
        them: exporting the model writes them all, and the solves after it
        carry them.

        Args:
            filepath: Path to write the LP file
        """
        jl = get_julia()

        if self.solver_method == "benders":
            # Benders builds its master and subproblems inside solve(); there is
            # no single model to export.
            logger.debug("Benders decomposition: no master LP to export")
            return
        if self._jl_model is None:
            raise RuntimeError("Model not built. Call build_model() first.")

        jl_once(jl, "using JuMP")
        # The file is the whole model: the rows that wait for a solution to
        # need them (optimize_on_demand!) go into the model first
        jl_once(jl, "ESFEX.write_waiting_rows!")(self._jl_model)
        jl_once(jl, "write_to_file")(self._jl_model, filepath.replace(chr(92), "/"))

        logger.debug(f"MasterProblem LP exported to: {filepath}")

    # ── NPV-based retirement (system setting npv_retirement) ────────────────

    def _unit_index(self, kind: str, key: str) -> Optional[int]:
        """1-based Julia index of generator or battery *key*."""
        units = (self.system_config.generators if kind == "generator"
                 else self.system_config.batteries)
        keys = list(units.keys())
        return keys.index(key) + 1 if key in keys else None

    def _jl_units(self, units: List[tuple]) -> Any:
        """Julia ``Vector{UnitNPV}`` of ``(kind, key, bus)`` units."""
        jl = get_julia()
        ESFEX = get_esfex_module()
        vec = jl_once(jl, "Vector{ESFEX.UnitNPV}")()
        name = str(getattr(self.system_config, 'name', 'primary'))
        for kind, key, bus in units:
            idx = self._unit_index(kind, key)
            if idx is not None:
                jl_once(jl, "push!")(vec, ESFEX.UnitNPV(kind, idx, int(bus), name, 0.0, 0.0, True))
        return vec

    def _with_npv_retirements(self, jl_input: Any) -> Any:
        """*jl_input* with the units retired by the NPV iteration: the ones an
        earlier myopic year retired (no decommissioning again) and the ones
        this master retired so far (decommissioned in its first year)."""
        if not (self._retired_carried or self.npv_retirements):
            return jl_input
        ESFEX = get_esfex_module()
        if self._retired_carried:
            jl_input = ESFEX.retire_units(
                jl_input, self._jl_units(self._retired_carried), decommission=False)
        if self.npv_retirements:
            jl_input = ESFEX.retire_units(jl_input, self._jl_units(
                [(r["kind"], r["key"], r["bus"]) for r in self.npv_retirements]))
        return jl_input

    def _npv_result(self) -> Any:
        """The solved plan (Julia ``MasterProblemResult``) with the units'
        operation, for their NPV."""
        if self.solver_method == "benders":
            return self._benders_solution
        return get_esfex_module().extract_master_solution(
            self._jl_model, self._jl_vars, self._jl_input, unit_operation=True,
            solution=self._solved_values())

    def _unit_npvs(self, result: Any) -> List[Dict[str, Any]]:
        """NPV ($) of each existing unit in the solved plan *result*
        (Julia ``unit_npvs``), as dicts with kind, key, name, bus (1-based,
        the master's location), node (0-based), npv and retire (below the
        threshold)."""
        jl = get_julia()
        ESFEX = get_esfex_module()
        npvs = ESFEX.unit_npvs(result, self._jl_input,
                               npv_threshold=self.npv_threshold,
                               extra_years=self.npv_extra_years)
        node_of = jl_once(jl, "(inp, b) -> inp.network.bus_to_node[b]")
        out = []
        for u in npvs:
            kind = str(u.unit_type)
            units = (self.system_config.generators if kind == "generator"
                     else self.system_config.batteries)
            key = list(units.keys())[int(u.unit_idx) - 1]
            if self._npv_unit_keys is not None and key not in self._npv_unit_keys:
                continue
            bus = int(u.node)
            out.append({
                "kind": kind, "key": key,
                "name": str(getattr(units[key], 'name', key)),
                "bus": bus, "node": int(node_of(self._jl_input, bus)) - 1,
                "npv": float(u.npv),
                "retire": bool(u.recommend_retirement),
            })
        return out

    # The solved model the NPV iteration falls back on when a re-solve fails
    _SOLVED_STATE = ("_jl_model", "_solution", "_jl_vars", "_jl_input", "_jl_scenarios",
                     "_benders_result", "_benders_solution", "solver_method")

    def _solve_npv_retirement(self, status: int) -> int:
        """NPV-based retirement around the solve: while the plan is optimal,
        retire the existing units whose NPV is below the threshold for the
        whole horizon, rebuild and re-solve; stop when no new unit is below
        it or after ``npv_retirement_max_iterations`` rounds. Each retired
        unit is added to ``npv_retirements`` with its NPV and round.

        A re-solve that is not optimal (or fails), that curtails more
        above the annual curtailment limit than the plan before (retiring
        the store that held the limit: under the hard limit of earlier
        versions such a re-solve was infeasible), or whose total cost is
        above the plan before's (relative 1e-6: retiring the units saved
        less than it cost elsewhere; Julia ``npv_round_reference_cost``)
        undoes its round: the last optimal model and its retirements are
        kept, a warning names the units of the undone round and the reason,
        and the iteration stops (the run goes on with that plan). Returns
        the status of the plan kept."""
        ESFEX = get_esfex_module()
        rounds = 0
        while status == 1:
            result = self._npv_result()
            npvs = self._unit_npvs(result)
            for u in npvs:
                logger.debug(f"  NPV {u['kind']} {u['name']} (node {u['node']}, "
                             f"bus {u['bus']}): ${u['npv']:,.0f}")
            flagged = [u for u in npvs if u["retire"]]
            if not flagged:
                logger.info(
                    f"NPV retirement: no existing unit below the threshold "
                    f"(${self.npv_threshold:,.0f}) after {rounds} round(s)")
                break
            if rounds >= self.npv_max_iterations:
                logger.warning(
                    f"NPV retirement: {len(flagged)} unit(s) still below the "
                    f"threshold after {rounds} round(s) "
                    f"(npv_retirement_max_iterations); keeping them")
                break
            rounds += 1
            logger.info(
                f"NPV retirement, round {rounds}: retiring {len(flagged)} unit(s): "
                + ", ".join(f"{u['name']} at node {u['node']} (NPV ${u['npv']:,.0f})"
                            for u in flagged))
            kept = {a: getattr(self, a) for a in self._SOLVED_STATE}
            excess_before = self._curtailment_excess_mwh()
            # The plan before's total cost, past the horizon of a myopic
            # year's master the units' later years as their NPV counts them
            cost_before = float(ESFEX.npv_round_reference_cost(
                result, self._jl_input,
                self._jl_units([(u["kind"], u["key"], u["bus"]) for u in flagged]),
                extra_years=self.npv_extra_years))
            n_before = len(self.npv_retirements)
            for u in flagged:
                u = dict(u, iteration=rounds)
                u.pop("retire")
                self.npv_retirements.append(u)
            try:
                self.build_model(use_representative_days=self._use_rep_days)
                if self._jl_model is not None and kept["_jl_model"] is not None:
                    # The same network: the line limits of the plan before
                    jl_once(get_julia(), "ESFEX.carry_line_limits!")(
                        self._jl_model, kept["_jl_model"])
                status = self._solve_once()
            except Exception as e:  # noqa: BLE001 — a failed re-solve is undone
                status, self._last_status = 0, f"error: {e}"
            why = f"is not optimal ({self._last_status})"
            if status == 1:
                excess = self._curtailment_excess_mwh()
                if excess > excess_before * (1 + 1e-6) + 1e-3:
                    status = 0
                    why = (f"curtails {excess / 1e3:,.4g} GWh/yr above the annual "
                           f"curtailment limit (the plan before: {excess_before / 1e3:,.4g})")
                else:
                    cost = self._plan_cost()
                    if bool(ESFEX.cost_grew(cost_before, cost)):
                        status = 0
                        why = (f"raises the plan's total cost to "
                               f"${cost:,.0f} (the plan before: "
                               f"${cost_before:,.0f})")
            if status != 1:
                undone = self.npv_retirements[n_before:]
                del self.npv_retirements[n_before:]
                for a, v in kept.items():
                    setattr(self, a, v)
                logger.warning(
                    f"NPV retirement, round {rounds}: the master re-solve after retiring "
                    + ", ".join(f"{u['name']} at node {u['node']}" for u in undone)
                    + f" {why}; keeping these units and the last optimal plan")
                return 1
        return status

    def _plan_cost(self) -> float:
        """Objective ($) of the solved master: the plan's total cost."""
        if self.solver_method == "benders":
            return float(self._benders_solution.objective)
        return float(jl_once(get_julia(), "objective_value")(self._jl_model))

    def _curtailment_excess_mwh(self) -> float:
        """MWh/yr the solved master curtails above its annual curtailment
        limits (Julia ``curtailment_excess_mwh``; under Benders, what the
        plan's day subproblems curtail above them); 0 without a model."""
        if self.solver_method == "benders":
            result = self._benders_result
            return 0.0 if result is None else float(result.curtailment_excess_mwh)
        if self._jl_model is None:
            return 0.0
        try:
            return float(get_esfex_module().curtailment_excess_mwh(self._jl_model))
        except Exception:  # noqa: BLE001 — a Benders result, or no values
            return 0.0

    def solve(self) -> int:
        """
        Solve the master problem; with the system's ``npv_retirement`` on,
        retire the existing units whose NPV is below the threshold and
        re-solve (:meth:`_solve_npv_retirement`).

        Returns:
            PuLP-compatible status code (1 = optimal)
        """
        status = self._solve_once()
        if self.npv_retirement:
            status = self._solve_npv_retirement(status)
        return status

    def _solve_once(self) -> int:
        """Solve the built master problem once."""
        jl = get_julia()
        # Line losses of this solve (none under Benders)
        self.loss_totals = None
        self._solution = None

        if self.solver_method == "benders":
            return self._solve_benders()

        if self._jl_model is None:
            raise RuntimeError("Model not built. Call build_model() first.")

        logger.debug("Solving MasterProblem...")

        # The model goes to Julia as an argument, never through a global of
        # Main: a global kept the solved master, its solver's memory
        # included, alive for the whole dispatch that follows
        model = self._jl_model
        jl_once(jl, "using JuMP")
        # Solver output from config, through MOI.Silent: every solver has it,
        # while a raw parameter name ("output_flag") is HiGHS's own and GLPK
        # rejects it
        jl.seval("unset_silent" if self._solver.verbose else "set_silent")(model)
        logger.debug(f"Solver verbose={self._solver.verbose}, calling optimize!...")
        # NUMERICAL_ERROR: one more solve with the solver's retry parameters
        jl_once(jl, "ESFEX.optimize_master!")(model)
        self.loss_totals = line_loss_totals(self._jl_model)

        status = jl_once(jl, "termination_status")(model)
        status_str = str(status)
        self._last_status = status_str

        primal_status = str(jl_once(jl, "primal_status")(model))
        logger.info(f"MasterProblem termination: {status_str}, primal: {primal_status}")

        if "INFEASIBLE" in status_str:
            logger.error("MasterProblem INFEASIBLE — check constraints")
            return -1
        elif "UNBOUNDED" in status_str:
            return -2
        # A plan the solver holds when it stopped at a limit (time,
        # iterations…) is feasible: use it, as the dispatch does
        accepted = "OPTIMAL" in status_str or _accept_limit_incumbent(
            jl, model, status_str, primal_status, "The master problem solver",
            "raise solver.time_limit (or loosen solver.gap) to close the gap.")
        if accepted:
            obj_val = float(jl_once(jl, "objective_value")(model))
            logger.info(f"MasterProblem objective value: {obj_val:,.2f}")
            ESFEX = get_esfex_module()
            jl_result = None
            # Detailed solution summary: hundreds of lines per solve, so at
            # debug level (the run log, or -v)
            try:
                jl_result = ESFEX.extract_master_solution(
                    self._jl_model, self._jl_vars, self._jl_input,
                    solution=self._solved_values())
                logger.debug(str(ESFEX.log_solution_summary(jl_result, self._jl_input)))
            except Exception as e:
                logger.warning(f"log_solution_summary skipped: {e}")
            return 1
        if _is_limit_status(status_str):
            logger.error(
                f"MasterProblem solver stopped at {status_str} without a feasible "
                f"plan (primal={primal_status}). Raise solver.time_limit; for a "
                "large LP master, barrier without crossover (Gurobi method: "
                "barrier, crossover: off) is usually much faster than the "
                "default method.")
        else:
            # With no LP method in the configuration the master was solved
            # by `master_default_method` and then by `master_method_fallback`
            after = {"highs": "the simplex", "gurobi": "Gurobi's own choice"}
            note = (f" Neither {'HiGHS' if self._solver.name == 'highs' else 'Gurobi'}'s "
                    "interior point, the master's method when the configuration "
                    f"sets none, nor {after[self._solver.name]} that follows it "
                    "decided the problem."
                    if master_method_fallback(self.esfex_config, self.solver_method)
                    else "")
            logger.error(
                f"MasterProblem solver failed: status={status_str}, "
                f"primal={primal_status}.{note}"
            )
        return 0

    def conflict(self, limit: int = 20) -> list[str]:
        """Constraints and bounds of an infeasible master that cannot hold
        together (the solver's irreducible infeasible subsystem), at most
        *limit* of them; empty when the solver cannot compute one (HiGHS
        and Gurobi can), under Benders, or when no model was solved."""
        if self._jl_model is None or self.solver_method == "benders":
            return []
        try:
            return [str(c) for c in get_esfex_module().master_conflict(
                self._jl_model, limit=limit)]
        except Exception as e:  # diagnosis only: never mask the failure
            logger.debug(f"No conflict for the master: {e}")
            return []

    def diagnostics(self, top_n: int = 20) -> Optional[Dict[str, dict]]:
        """Binding constraint families, top duals and paid slacks of the
        solved master (Julia ``master_diagnostics``), as
        :func:`esfex.io.master_diagnostics.from_julia` groups keyed by
        ``year_{YYYY}`` (``all``: rows without a year in a master of several
        years). ``None`` under Benders, without a solved model, or when the
        extraction fails (it never fails the run)."""
        if self._jl_model is None or self.solver_method == "benders":
            return None
        from esfex.io.master_diagnostics import from_julia
        try:
            ESFEX = get_esfex_module()
            if not bool(ESFEX.JuMP.has_values(self._jl_model)):
                return None
            diag = ESFEX.master_diagnostics(
                self._jl_model, self._jl_vars, self._jl_input, top_n=top_n,
                solution=self._solved_values())
            return from_julia(diag, self.years)
        except Exception as e:  # diagnosis only: never fail the run
            logger.warning(f"Master diagnostics skipped: {e}")
            return None

    def master_operation(self) -> Optional[Dict[str, Any]]:
        """The solved master's operation on the days it models (Julia
        ``extract_master_operation``), per unit and node, in the layout of
        :mod:`esfex.io.master_operation` (without dates). ``None`` under
        Benders (its days are subproblems), before a solve or without
        values."""
        if self._jl_model is None or self.solver_method == "benders":
            return None
        from esfex.io.master_operation import operation_from_julia
        ESFEX = get_esfex_module()
        if not bool(ESFEX.JuMP.has_values(self._jl_model)):
            return None
        ops = ESFEX.extract_master_operation(self._jl_model, self._jl_input,
                                             solution=self._solved_values())
        if len(ops) == 0:
            return None
        inp = self._jl_input
        scenarios = ([(str(s.get("name", f"scenario_{k + 1}")), float(s.get("probability", 0.0)))
                      for k, s in enumerate(self.stochastic_scenarios)]
                     if self.use_stochastic else [])
        return operation_from_julia(
            ops,
            generators=[str(g.name) for g in inp.generators],
            technologies=[str(t.name) for t in inp.technologies],
            batteries=[str(b.name) for b in inp.batteries],
            battery_technologies=[str(b.name) for b in inp.battery_technologies],
            years=[int(y) for y in self.years],
            steps_per_year=HOURS_STD_YEAR // max(1, int(self.temporal_resolution_hours)),
            scenarios=scenarios,
        )

    def _solve_benders(self) -> int:
        """Solve the master problem by Benders decomposition.

        Runs the full investment-master / operational-subproblem iteration in
        Julia and stores the recovered ``MasterProblemResult`` for downstream
        extraction. Returns a PuLP-compatible status code (1 = optimal).
        """
        ESFEX = get_esfex_module()
        if self._jl_input is None:
            raise RuntimeError("Model not built. Call build_model() first.")

        processes = self.benders_processes or "automatic"
        logger.info(
            "Solving MasterProblem by Benders decomposition "
            f"(max_iter={self.benders_max_iterations}, "
            f"tol={self.benders_tolerance}, processes={processes})..."
        )
        self._benders_result = ESFEX.run_benders_decomposition(
            self._jl_input,
            max_iterations=self.benders_max_iterations,
            tolerance=self.benders_tolerance,
            verbose_benders=self._solver.verbose,
            record_unit_operation=self.npv_retirement,
            debug_lp_dir=str(self.debug_lp_dir or ""),
            processes=self.benders_processes,
        )
        self._benders_solution = self._benders_result.solution

        status_str = str(self._benders_solution.status)
        self._last_status = status_str
        gap = float(self._benders_result.gap)
        iters = int(self._benders_result.iterations)
        obj = float(self._benders_result.objective)
        logger.info(
            f"Benders finished: {status_str} in {iters} iteration(s), "
            f"gap={gap * 100:.4f}%, objective={obj:,.2f}"
        )
        if not bool(self._benders_result.converged) and np.isfinite(obj):
            # The best plan of a loop that stopped before the gap closed is
            # feasible: use it, as the monolithic master's plan at a limit
            bound = float(self._benders_result.lb_history[-1])
            logger.warning(
                "Benders stopped at %s after %d iteration(s) with a FEASIBLE plan "
                "— accepting it (objective=%.6g, bound=%.6g, gap=%.2f%%). It is "
                "valid but not proven optimal; raise "
                "master_problem.benders_max_iterations (or loosen "
                "benders_tolerance) to close the gap.",
                status_str.split(".")[-1], iters, obj, bound, gap * 100.0)
            return 1
        if "OPTIMAL" in status_str:
            return 1
        elif "INFEASIBLE" in status_str:
            return -1
        elif "UNBOUNDED" in status_str:
            return -2
        return 0

    def get_solution_values(self) -> Dict[str, Any]:
        """
        Extract all solution values from the solved model.

        Returns:
            Dictionary with investment decisions and costs
        """
        if self.solver_method == "benders":
            if self._benders_solution is None:
                raise RuntimeError("Benders not solved. Call solve() first.")
            return self._convert_result(self._benders_solution)

        ESFEX = get_esfex_module()

        if self._jl_model is None:
            raise RuntimeError("Model not built. Call build_model() first.")

        jl_result = ESFEX.extract_master_solution(
            self._jl_model,
            self._jl_vars,
            self._jl_input,
            solution=self._solved_values(),
        )

        # Convert Julia result to Python dictionary
        return self._convert_result(jl_result)

    def _convert_result(self, jl_result: Any) -> Dict[str, Any]:
        """Convert Julia MasterProblemResult to Python dictionary."""
        return self._convert_single_result(jl_result)

    def _convert_single_result(self, jl_result: Any) -> Dict[str, Any]:
        """
        Convert a single Julia MasterProblemResult to Python dictionary.

        Extracted as helper to support MGA conversion of multiple alternatives.

        Returns a structure matching the legacy MasterProblem.py format:
        {
            year: {
                'tech_investment': {'tech_investment_power_t_n': value, ...},
                'bat_tech_power_investment': {'bat_tech_investment_power_bt_n': value, ...},
                'bat_tech_capacity_investment': {'bat_tech_investment_capacity_bt_n': value, ...},
                'transfer_investment': {'transfer_investment_i_j': value, ...},
                'converter_investment': {'converter_investment_acdc_c': MW, ...},
                'reservoir_investment': {'reservoir_investment_g_n': MWh, ...},
                're_penetration_ratio': float,
            },
            ...
        }

        Plus additional metadata keys at the top level.
        """
        num_years = len(self.years)
        num_nodes = self.system_config.num_nodes
        to_buses, bus_of = self._original_bus_layout()

        # Build legacy-compatible solution structure keyed by actual year
        solution = {}

        for y_idx in range(1, num_years + 1):
            year = self.years[y_idx - 1]  # Convert 1-indexed to actual year

            solution[year] = {
                'tech_investment': {},
                'bat_tech_power_investment': {},
                'bat_tech_capacity_investment': {},
                'transfer_investment': {},
                'converter_investment': {},
                'reservoir_investment': {},
                're_penetration_ratio': 0.0,
            }

            # Technology investments: Julia 1-indexed → Python 0-indexed keys
            for t_jl in jl_result.tech_investment[y_idx].keys():
                t_py = int(t_jl) - 1  # Convert to 0-indexed
                node_values = to_buses(jl_result.tech_investment[y_idx][t_jl])
                for n in range(len(node_values)):
                    value = float(node_values[n])
                    if value > 1e-6:
                        key = f"tech_investment_power_{t_py}_{n}"
                        solution[year]['tech_investment'][key] = value

            # Battery technology power investments
            for bt_jl in jl_result.bat_tech_power_investment[y_idx].keys():
                bt_py = int(bt_jl) - 1  # Convert to 0-indexed
                node_values = to_buses(jl_result.bat_tech_power_investment[y_idx][bt_jl])
                for n in range(len(node_values)):
                    value = float(node_values[n])
                    if value > 1e-6:
                        key = f"bat_tech_investment_power_{bt_py}_{n}"
                        solution[year]['bat_tech_power_investment'][key] = value

            # Battery technology capacity investments
            for bt_jl in jl_result.bat_tech_capacity_investment[y_idx].keys():
                bt_py = int(bt_jl) - 1  # Convert to 0-indexed
                node_values = to_buses(jl_result.bat_tech_capacity_investment[y_idx][bt_jl])
                for n in range(len(node_values)):
                    value = float(node_values[n])
                    if value > 1e-6:
                        key = f"bat_tech_investment_capacity_{bt_py}_{n}"
                        solution[year]['bat_tech_capacity_investment'][key] = value

            # Transmission investments: one value per corridor, Julia
            # 1-indexed → Python 0-indexed keys, the lower bus first
            for key, val in jl_result.transfer_investment[y_idx].items():
                i_py, j_py = sorted((bus_of(int(key[0]) - 1), bus_of(int(key[1]) - 1)))
                value = float(val)
                if value > 1e-6:
                    trans_key = f"transfer_investment_{i_py}_{j_py}"
                    solution[year]['transfer_investment'][trans_key] = value

            # Converter investments: ("acdc" | "freq", 1-indexed in the
            # master's list) → 0-indexed keys in the system's list
            for key, val in jl_result.converter_investment[y_idx].items():
                value = float(val)
                if value > 1e-6:
                    kind, c = str(key[0]), int(key[1]) - 1
                    index = self._master_converters.get(kind)
                    conv_key = f"converter_investment_{kind}_{index[c] if index else c}"
                    solution[year]['converter_investment'][conv_key] = value

            # Reservoir capacity built (MWh) per generator and location
            res_inv = getattr(jl_result, 'reservoir_investment', None)
            if res_inv is not None:
                for g_jl in res_inv[y_idx].keys():
                    loc_values = to_buses(res_inv[y_idx][g_jl])
                    for n, value in enumerate(loc_values):
                        if float(value) > 1e-6:
                            key = f"reservoir_investment_{int(g_jl) - 1}_{n}"
                            solution[year]['reservoir_investment'][key] = float(value)

            # RE penetration ratio
            re_by_year = np.array(jl_result.re_penetration_by_year)
            if y_idx <= len(re_by_year):
                solution[year]['re_penetration_ratio'] = float(re_by_year[y_idx - 1])

        # Build structured format for detailed analysis
        tech_investment = {}
        bat_tech_power_investment = {}
        bat_tech_capacity_investment = {}
        gen_life_extension = {}
        bat_life_extension = {}
        cumulative_gen_capacity = {}
        cumulative_bat_capacity = {}
        cumulative_bat_power = {}
        cumulative_tech_capacity = {}
        cumulative_bat_tech_power = {}
        cumulative_bat_tech_capacity = {}

        for y_idx in range(1, num_years + 1):
            tech_investment[y_idx] = {}
            bat_tech_power_investment[y_idx] = {}
            bat_tech_capacity_investment[y_idx] = {}
            gen_life_extension[y_idx] = {}
            bat_life_extension[y_idx] = {}
            cumulative_gen_capacity[y_idx] = {}
            cumulative_bat_capacity[y_idx] = {}
            cumulative_bat_power[y_idx] = {}
            cumulative_tech_capacity[y_idx] = {}
            cumulative_bat_tech_power[y_idx] = {}
            cumulative_bat_tech_capacity[y_idx] = {}

            for t_jl in jl_result.tech_investment[y_idx].keys():
                tech_investment[y_idx][int(t_jl)] = to_buses(
                    jl_result.tech_investment[y_idx][t_jl]
                )

            for bt_jl in jl_result.bat_tech_power_investment[y_idx].keys():
                bat_tech_power_investment[y_idx][int(bt_jl)] = to_buses(
                    jl_result.bat_tech_power_investment[y_idx][bt_jl]
                )
                bat_tech_capacity_investment[y_idx][int(bt_jl)] = to_buses(
                    jl_result.bat_tech_capacity_investment[y_idx][bt_jl]
                )

            for g_jl in jl_result.gen_life_extension[y_idx].keys():
                gen_life_extension[y_idx][int(g_jl)] = to_buses(
                    jl_result.gen_life_extension[y_idx][g_jl], flags=True
                )

            for b_jl in jl_result.bat_life_extension[y_idx].keys():
                bat_life_extension[y_idx][int(b_jl)] = to_buses(
                    jl_result.bat_life_extension[y_idx][b_jl], flags=True
                )

            for g_jl in jl_result.cumulative_gen_capacity[y_idx].keys():
                cumulative_gen_capacity[y_idx][int(g_jl)] = to_buses(
                    jl_result.cumulative_gen_capacity[y_idx][g_jl]
                )

            for b_jl in jl_result.cumulative_bat_capacity[y_idx].keys():
                cumulative_bat_capacity[y_idx][int(b_jl)] = to_buses(
                    jl_result.cumulative_bat_capacity[y_idx][b_jl]
                )

            for b_jl in jl_result.cumulative_bat_power[y_idx].keys():
                cumulative_bat_power[y_idx][int(b_jl)] = to_buses(
                    jl_result.cumulative_bat_power[y_idx][b_jl]
                )

            for t_jl in jl_result.cumulative_tech_capacity[y_idx].keys():
                cumulative_tech_capacity[y_idx][int(t_jl)] = to_buses(
                    jl_result.cumulative_tech_capacity[y_idx][t_jl]
                )

            for bt_jl in jl_result.cumulative_bat_tech_power[y_idx].keys():
                cumulative_bat_tech_power[y_idx][int(bt_jl)] = to_buses(
                    jl_result.cumulative_bat_tech_power[y_idx][bt_jl]
                )

            for bt_jl in jl_result.cumulative_bat_tech_capacity[y_idx].keys():
                cumulative_bat_tech_capacity[y_idx][int(bt_jl)] = to_buses(
                    jl_result.cumulative_bat_tech_capacity[y_idx][bt_jl]
                )

        # Fuel storage, routes and electrolyzers (#89): {kind: {year index:
        # {fuel or electrolyzer index: values per node/route/bus}}}, 1-based
        fuel_investment = {}
        jl_fi = getattr(jl_result, 'fuel_investment', None)
        if jl_fi is not None:
            for kind in jl_fi.keys():
                fuel_investment[str(kind)] = {
                    int(y): {(k if isinstance(k, (int, str)) else str(k)):
                             np.asarray(v, dtype=float)
                             for k, v in by.items()}
                    for y, by in jl_fi[kind].items()}

        return {
            # Legacy-compatible solution keyed by year
            'solution': solution,
            'fuel_investment': fuel_investment,
            # Metadata
            'status': str(jl_result.status),
            'objective': float(jl_result.objective),
            'solve_time': float(jl_result.solve_time),
            # Overnight cost of each year's builds (what the budget limits)
            'total_investment_by_year': np.array(jl_result.total_investment_by_year),
            # What counts against the annual budget per year (1-based; 0 and
            # below = years planned before the first modelled one)
            'budget_spent': {int(y): float(v) for y, v in
                             dict(getattr(jl_result, 'budget_spent', {})).items()},
            # The investment in it: the capital paid in each of those years
            'budget_investment': {int(y): float(v) for y, v in
                                  dict(getattr(jl_result, 'budget_investment', {})).items()},
            # Investment annuities paid each year (what the objective charges)
            'annuity_cost_by_year': np.array(getattr(jl_result, 'annuity_cost_by_year', []),
                                             dtype=float),
            # The annuity streams behind them: (build year index 1-based,
            # life in years, annuity $ per year)
            'annuity_streams': [
                (int(y), float(life), float(a))
                for (y, life, a) in getattr(jl_result, 'annuity_streams', [])],
            'total_operational_by_year': np.array(jl_result.total_operational_cost_by_year),
            're_penetration_by_year': np.array(jl_result.re_penetration_by_year),
            're_penetration_by_system': {
                str(k): list(v) for k, v in dict(jl_result.re_penetration_by_system).items()
            },
            # Renewable generation over demand, the growth cap's base
            're_demand_share_by_system': {
                str(k): list(v) for k, v in
                dict(getattr(jl_result, 're_demand_share_by_system', {})).items()
            },
            # Structured format (1-indexed, for detailed analysis)
            'tech_investment': tech_investment,
            'bat_tech_power_investment': bat_tech_power_investment,
            'bat_tech_capacity_investment': bat_tech_capacity_investment,
            'gen_life_extension': gen_life_extension,
            'bat_life_extension': bat_life_extension,
            'cumulative_gen_capacity': cumulative_gen_capacity,
            'cumulative_bat_capacity': cumulative_bat_capacity,
            'cumulative_bat_power': cumulative_bat_power,
            'cumulative_tech_capacity': cumulative_tech_capacity,
            'cumulative_bat_tech_power': cumulative_bat_tech_power,
            'cumulative_bat_tech_capacity': cumulative_bat_tech_capacity,
        }

    def _original_bus_layout(self):
        """``(to_buses, bus_of)``: lay master results out on the system's own
        buses.

        With ``network_reduction`` the master solves on the reduced network,
        whose bus ``k`` is original bus ``retained_original_indices[k]``; the
        runner, the myopic history and the dispatch index master results by
        the original buses. ``to_buses(values, flags=False)`` returns a
        per-bus array on the original buses: eliminated buses hold no
        capacity (0), and a per-unit status flag (``flags``, e.g. life
        extension) takes the value of a retained bus of the same node.
        ``bus_of(k)`` maps a reduced bus index. Both are identities without
        reduction.
        """
        rm = getattr(self, "_reduction_map", None)
        if rm is None or not rm.n_original_buses or not rm.n_reduced_buses:
            return (lambda values, flags=False: np.array(values, dtype=float)), (lambda k: k)
        retained = list(rm.retained_original_indices)
        parent = [b.parent_node for b in (self.system_config.buses or [])]

        def to_buses(values, flags=False):
            arr = np.array(values, dtype=float)
            if arr.ndim != 1 or len(arr) != len(retained):
                return arr
            out = np.zeros(rm.n_original_buses)
            if flags:
                node_value = {}
                for r, o in enumerate(retained):
                    node_value.setdefault(parent[o], arr[r])
                out[:] = [node_value.get(parent[o], 1.0) if o < len(parent) else 1.0
                          for o in range(rm.n_original_buses)]
            out[retained] = arr
            return out

        def bus_of(k):
            return retained[k] if 0 <= k < len(retained) else k

        return to_buses, bus_of

    def get_investment_decisions(self) -> Dict[str, Any]:
        """
        Get investment decisions.

        Returns:
            Dictionary with investment decisions by year, where each year contains:
            - 'tech_investment': {'tech_investment_power_t_n': value, ...}
            - 'bat_tech_power_investment': {'bat_tech_investment_power_bt_n': value, ...}
            - 'bat_tech_capacity_investment': {'bat_tech_investment_capacity_bt_n': value, ...}
            - 'transfer_investment': {'transfer_investment_i_j': value, ...}
        """
        result = self.get_solution_values()
        solution = result.get('solution', {})

        # Return format keyed by year
        investments = {}
        for year, year_data in solution.items():
            investments[year] = {
                'tech_investment': year_data.get('tech_investment', {}),
                'bat_tech_power_investment': year_data.get('bat_tech_power_investment', {}),
                'bat_tech_capacity_investment': year_data.get('bat_tech_capacity_investment', {}),
                'transfer_investment': year_data.get('transfer_investment', {}),
            }

        return {
            'investments': investments,
            'total_investment_by_year': result['total_investment_by_year'],
        }

    def get_retirement_decisions(self) -> Dict[str, Any]:
        """
        Get the life extension decisions of existing generators and batteries.

        Returns:
            Dictionary with 'gen_life_extension' and 'bat_life_extension', each
            by year (1-indexed year keys)
        """
        result = self.get_solution_values()
        return {
            'gen_life_extension': result['gen_life_extension'],
            'bat_life_extension': result['bat_life_extension'],
        }

    def get_year_investments(self, year: int) -> Dict[str, Any]:
        """
        Get investment decisions for a specific year in legacy format.

        This matches the legacy MasterProblem.get_year_investments() method.

        Args:
            year: The actual year (e.g., 2025, 2026, ...)

        Returns:
            Dictionary with all investment decisions for the year:
            - Keys like 'tech_investment_power_0_0', 'bat_tech_investment_power_0_0', etc.
        """
        result = self.get_solution_values()
        solution = result.get('solution', {})

        if year not in solution:
            return {}

        year_data = solution[year]
        year_investments = {}

        # Merge all investment types into a single dict
        year_investments.update(year_data.get('tech_investment', {}))
        year_investments.update(year_data.get('bat_tech_power_investment', {}))
        year_investments.update(year_data.get('bat_tech_capacity_investment', {}))
        year_investments.update(year_data.get('transfer_investment', {}))
        year_investments.update(year_data.get('converter_investment', {}))
        year_investments.update(year_data.get('reservoir_investment', {}))

        return year_investments

    def get_cumulative_capacity(self, year_idx: int = None, year: int = None) -> Dict[str, Any]:
        """
        Get cumulative capacity for a specific year.

        Args:
            year_idx: Year index (1-indexed Julia style) - deprecated, use year instead
            year: Actual year (e.g., 2025, 2026, ...)

        Returns:
            Dictionary with cumulative capacities (empty for a year outside the
            horizon):
            - 'gen': {gen_idx (1-indexed): np.array per node}
            - 'bat': {bat_idx (1-indexed): np.array per node}
            - 'tech': {tech_idx (1-indexed): np.array per node}
            - 'bat_tech_power': {bat_tech_idx (1-indexed): np.array per node}
            - 'bat_tech_capacity': {bat_tech_idx (1-indexed): np.array per node}
        """
        result = self.get_solution_values()

        # Convert year to year_idx if provided
        if year is not None:
            try:
                year_idx = self.years.index(year) + 1  # Convert to 1-indexed
            except ValueError:
                return {'gen': {}, 'bat': {}}
        elif year_idx is None:
            year_idx = 1

        return {
            'gen': result['cumulative_gen_capacity'].get(year_idx, {}),
            'bat': result['cumulative_bat_capacity'].get(year_idx, {}),
            'tech': result['cumulative_tech_capacity'].get(year_idx, {}),
            'bat_tech_power': result['cumulative_bat_tech_power'].get(year_idx, {}),
            'bat_tech_capacity': result['cumulative_bat_tech_capacity'].get(year_idx, {}),
        }

    def get_objective_value(self) -> float:
        """Get the objective function value (NPV of total costs, $)."""
        jl = get_julia()

        if self._jl_model is None:
            return float("nan")

        return float(jl_once(jl, "objective_value")(self._jl_model))

    def export_solution(self, filepath: str) -> None:
        """
        Export the solution to a CSV file (legacy-compatible format).

        Matches the legacy MasterProblem.export_solution() method.

        Args:
            filepath: Path to save the CSV file
        """
        import pandas as pd

        result = self.get_solution_values()
        solution = result.get('solution', {})

        if not solution:
            logger.warning("No solution to export")
            return

        rows = []
        for year in self.years:
            year_data = solution.get(year, {})
            for inv_type in ['tech_investment', 'bat_tech_power_investment',
                           'bat_tech_capacity_investment', 'transfer_investment']:
                for key, value in year_data.get(inv_type, {}).items():
                    rows.append({
                        'Year': year,
                        'Investment_Type': inv_type,
                        'Component': key,
                        'Value': value
                    })

        df = pd.DataFrame(rows)
        df.to_csv(filepath, index=False)
        logger.debug(f"Solution exported to {filepath}")

    @property
    def solution(self) -> Optional[Dict[str, Any]]:
        """
        Get the legacy-compatible solution dictionary.

        This property provides direct access to the solution in the same
        format as the legacy MasterProblem.solution attribute.
        """
        if self._jl_model is None:
            return None

        result = self.get_solution_values()
        return result.get('solution', {})


class MGAAdapter:
    """
    Python adapter for the near-optimal alternative-generation family.

    Two methods share this adapter — selected via ``MGAConfig.method``:

    - ``"mga"`` (default): wraps Julia's ``run_mga_spores``, the classical
      MGA Hop-Skip-Jump loop that iteratively maximises diversity under a
      cost-slack constraint. Produces ``num_alternatives`` alts.
    - ``"spores"``: wraps Julia's ``run_spores``, which solves the entries
      of ``config.objectives`` in turn: ``capacity_scores`` (SPORES,
      Lombardi et al. 2020) ``num_alternatives`` times, the others once.

    The result format is identical between the two paths — each
    alternative carries an ``objective`` tag (always ``"hsj_diversity"``
    for the MGA path) so downstream consumers (runner export, viewer)
    can render them uniformly.
    """

    def __init__(
        self,
        master_adapter: 'MasterProblemAdapter',
        mga_config: Any,
    ):
        """
        Initialize MGA adapter.

        Args:
            master_adapter: Configured MasterProblemAdapter (NOT yet built)
            mga_config: MGAConfig with method, num_alternatives, slack_fraction,
                       objectives (only for method='spores'), etc.
        """
        self.master = master_adapter
        self.config = mga_config
        self._jl_result = None
        # The alternatives are solves of the monolithic master with one more
        # row and another objective
        if master_adapter is not None:
            master_adapter.solve_monolithic_instead(
                ["alternative plans (mga.enabled: MGA and SPORES)"])
        # Cached method name; defaults to "mga" so configs that predate
        # the Phase-1 schema keep working unchanged.
        self._method: str = getattr(mga_config, "method", "mga")

    def run(self, use_representative_days: bool = True) -> Dict[str, Any]:
        """
        Run MGA or SPORES depending on ``config.method``.

        Args:
            use_representative_days: Whether to use representative days

        Returns:
            Dictionary with all alternatives, each tagged with the
            objective that produced it.
        """
        # Create Julia input once and reuse for whichever method is
        # selected. ``_create_input`` builds the Pydantic-to-Julia
        # marshalled input without constructing the optimisation model —
        # both ``run_mga_spores`` and ``run_spores`` do that internally.
        # Units the NPV-based retirement retired stay out.
        jl_input = self.master._with_npv_retirements(self.master._create_input())

        if self._method == "spores":
            self._jl_result = self._run_spores(jl_input, use_representative_days)
        else:
            self._jl_result = self._run_mga(jl_input, use_representative_days)

        num_alts = int(self._jl_result.num_alternatives)
        logger.info(
            f"{self._method.upper()}: Generated {num_alts} alternatives "
            "(including cost-optimal)"
        )
        return self._convert_mga_result()

    def _run_mga(self, jl_input: Any, use_representative_days: bool) -> Any:
        """Classical MGA sweep — sequential HSJ diversity loop."""
        ESFEX = get_esfex_module()
        logger.info(
            f"MGA: Running with {self.config.num_alternatives} alternatives, "
            f"slack={self.config.slack_fraction * 100:.1f}%"
        )
        return ESFEX.run_mga_spores(
            jl_input,
            num_alternatives=self.config.num_alternatives,
            slack_fraction=self.config.slack_fraction,
            use_representative_days=use_representative_days,
            investment_threshold=self.config.investment_threshold,
            custom_constraints=self.master.investment_custom_constraints(),
        )

    def _run_spores(self, jl_input: Any, use_representative_days: bool) -> Any:
        """SPORES sweep — the declared objectives in turn.

        Each entry in ``config.objectives`` is mapped to the matching
        Julia ``Symbol`` and handed to ``ESFEX.run_spores`` as a
        vector, with the number of alternatives and the scoring algorithm
        of ``capacity_scores``. The schema already validates that at least
        one objective is present when ``method='spores'``."""
        ESFEX = get_esfex_module()
        from juliacall import Main as _jl
        import json as _json

        objectives = list(getattr(self.config, "objectives", []) or [])
        if not objectives:
            # Defensive guard — should be unreachable because the schema
            # validator catches this case, but raising here turns any
            # late mutation into an immediate, attributable error.
            raise ValueError(
                "MGAConfig.method='spores' requires a non-empty "
                "'objectives' list."
            )
        # SporesObjective enum members carry a ``.value`` (lowercase
        # snake_case); plain strings pass through.
        obj_strings = [
            o.value if hasattr(o, "value") else str(o)
            for o in objectives
        ]
        # Marshal Python list[str] → Julia Vector{Symbol}. We assemble a
        # literal ``Symbol[…]`` expression and seval it — ``json.dumps``
        # gives us Julia-compatible double-quoted strings (Python's
        # ``repr`` would emit single quotes, which Julia parses as
        # character literals).
        symbol_literals = ",".join(
            f"Symbol({_json.dumps(s)})" for s in obj_strings
        )
        obj_symbols = _jl.seval(f"Symbol[{symbol_literals}]")

        logger.info(
            f"SPORES: Running with {len(obj_strings)} objective(s) "
            f"({', '.join(obj_strings)}), "
            f"slack={self.config.slack_fraction * 100:.1f}%"
        )
        scoring = getattr(self.config, "scoring_algorithm", "evolving_average")
        return ESFEX.run_spores(
            jl_input,
            objectives=obj_symbols,
            spores_number=int(self.config.num_alternatives),
            scoring_algorithm=_jl.Symbol(scoring),
            slack_fraction=self.config.slack_fraction,
            use_representative_days=use_representative_days,
            investment_threshold=self.config.investment_threshold,
            custom_constraints=self.master.investment_custom_constraints(),
        )

    def _convert_mga_result(self) -> Dict[str, Any]:
        """
        Convert Julia MGAResult to Python dictionary.

        Returns:
            {
                'method': 'mga' | 'spores',
                'num_alternatives': int,       # found, with the cost-optimal plan
                'requested_alternatives': int, # asked for, without it
                'failures': [str],             # one per alternative not solved
                'slack_fraction': float,
                'optimal_cost': float,
                'alternatives': [
                    {
                        'alternative_id': int,
                        'is_optimal': bool,
                        'cost': float,
                        'diversity_objective': float or None,
                        'objective': str,      # SPORES tag, e.g. 'hsj_diversity'
                        'solution': {...},
                        ...
                    },
                    ...
                ]
            }
        """
        if self._jl_result is None:
            raise RuntimeError("No MGA result. Call run() first.")

        jl_result = self._jl_result
        num_alts = int(jl_result.num_alternatives)

        # Phase 2 added ``objective_labels`` to the MGAResult struct. The
        # back-compat constructor in types.jl defaults the labels to
        # "hsj_diversity" for MGA runs, so the field is always present;
        # we still guard against pre-Phase-2 result objects that might
        # surface from cached pickles or older Julia compiles.
        labels = getattr(jl_result, "objective_labels", None)
        labels = list(labels) if labels is not None else []
        labels = [
            (lbl.decode() if isinstance(lbl, bytes) else str(lbl))
            for lbl in labels
        ]

        alternatives = []
        for k in range(num_alts):
            jl_alt = jl_result.alternatives[k]
            alt_dict = self.master._convert_single_result(jl_alt)

            alt_dict['alternative_id'] = k
            alt_dict['is_optimal'] = (k == 0)
            alt_dict['cost'] = float(jl_result.alternative_costs[k])

            if k > 0 and k - 1 < len(jl_result.diversity_objectives):
                alt_dict['diversity_objective'] = float(
                    jl_result.diversity_objectives[k - 1]
                )
            else:
                alt_dict['diversity_objective'] = None

            # Objective tag — the SPORES objective that produced this alt,
            # or "cost_optimal" for the seed solve at index 0. Missing
            # labels (very old result files) default to the historically
            # accurate "hsj_diversity".
            if k == 0:
                alt_dict['objective'] = 'cost_optimal'
            else:
                label_idx = k - 1
                alt_dict['objective'] = (
                    labels[label_idx] if label_idx < len(labels)
                    else 'hsj_diversity'
                )

            alternatives.append(alt_dict)

        failures = [str(line) for line in (getattr(jl_result, "failures", None) or [])]
        return {
            'method': self._method,
            'num_alternatives': num_alts,
            'requested_alternatives': self.requested_alternatives(),
            'failures': failures,
            'slack_fraction': float(jl_result.slack_fraction),
            'optimal_cost': float(jl_result.optimal_cost),
            'alternatives': alternatives,
        }

    def requested_alternatives(self) -> int:
        """Alternatives the configuration asks for besides the cost-optimal
        plan: ``num_alternatives`` (MGA), or one per SPORES objective and
        ``num_alternatives`` for ``capacity_scores``."""
        if self._method == "spores":
            return sum(
                int(self.config.num_alternatives)
                if (o.value if hasattr(o, "value") else str(o)) == "capacity_scores"
                else 1
                for o in (getattr(self.config, "objectives", []) or [])
            )
        return int(self.config.num_alternatives)


class ElectrolyzerAdapter:
    """
    Python adapter for the Julia Electrolyzer model.

    Handles hydrogen production from electricity.
    """

    def __init__(
        self,
        num_nodes: int,
        num_hours: int,
        electrolyzer_config: Dict[str, Any],
        var_prefix: str = "",
    ):
        """
        Initialize the Electrolyzer adapter.

        Args:
            num_nodes: Number of nodes
            num_hours: Number of hours
            electrolyzer_config: Electrolyzer configuration dictionary
            var_prefix: Optional prefix for variable names
        """
        self.num_nodes = num_nodes
        self.num_hours = num_hours
        self.config = electrolyzer_config
        self.var_prefix = var_prefix

        self._jl_model = None
        self._jl_vars = None
        self._jl_config = None

        logger.debug(f"ElectrolyzerAdapter initialized: {num_nodes} nodes, {num_hours} hours")

    def _create_julia_config(self) -> Any:
        """Create the Julia ElectrolyzerConfig struct."""
        ESFEX = get_esfex_module()

        cfg = self.config
        n = self.num_nodes

        # Handle per-node arrays
        def to_vector(val, default=0.0):
            if isinstance(val, (list, np.ndarray)):
                return py_to_julia_vector(val)
            return py_to_julia_vector([val] * n)

        jl_config = ESFEX.ElectrolyzerConfig(
            to_vector(cfg.get('rated_power', [0.0] * n)),
            to_vector(cfg.get('eff_at_rated', [0.7] * n)),
            to_vector(cfg.get('eff_at_min', [0.6] * n)),
            float(cfg.get('energy_per_kg_h2', 50.0)),  # kWh/kg H2
            to_vector(cfg.get('ramp_up', [1.0] * n)),
            to_vector(cfg.get('ramp_down', [1.0] * n)),
            py_to_julia_vector(cfg.get('invest_cost', [0.0] * n)),
            to_vector(cfg.get('invest_max_power', [0.0] * n)),
            py_to_julia_vector(cfg.get('fixed_cost', [0.0] * n)),
            py_to_julia_vector(cfg.get('variable_cost', [0.0] * n)),
            float(cfg.get('water_cost', 0.0)),
            to_vector(cfg.get('life_time', [25.0] * n)),
        )

        return jl_config

    def create_variables(self, model: Any = None) -> Any:
        """
        Create electrolyzer variables in the model.

        Args:
            model: JuMP model to add variables to (creates new if None)

        Returns:
            ElectrolyzerVariables container
        """
        ESFEX = get_esfex_module()
        jl = get_julia()

        if model is None:
            # Create new model
            model = jl.seval("using JuMP; Model()")

        self._jl_model = model
        self._jl_config = self._create_julia_config()

        # Build variables
        self._jl_vars = jl_once(jl, "build_electrolyzer_variables!")(
            model, self._jl_config, self.num_nodes, self.num_hours,
            var_prefix=self.var_prefix)

        return self._jl_vars

    def add_constraints(self):
        """Add electrolyzer constraints to the model."""
        ESFEX = get_esfex_module()
        jl = get_julia()

        if self._jl_model is None or self._jl_vars is None:
            raise RuntimeError("Variables not created. Call create_variables() first.")

        jl_once(jl, "add_electrolyzer_constraints!")(
            self._jl_model, self._jl_vars, self._jl_config, self.num_nodes, self.num_hours)

    def get_objective_terms(self) -> Any:
        """Get objective function terms from the electrolyzer model."""
        ESFEX = get_esfex_module()

        if self._jl_vars is None:
            raise RuntimeError("Variables not created. Call create_variables() first.")

        return ESFEX.get_electrolyzer_objective_terms(
            self._jl_vars,
            self._jl_config,
            self.num_nodes,
            self.num_hours,
        )

    def get_solution_values(self) -> Dict[str, Any]:
        """
        Extract solution values after solving.

        Returns:
            Dictionary with electrolyzer solution values
        """
        ESFEX = get_esfex_module()

        if self._jl_model is None or self._jl_vars is None:
            raise RuntimeError("Model not built.")

        jl_result = ESFEX.extract_electrolyzer_solution(
            self._jl_model,
            self._jl_vars,
            self._jl_config,
            self.num_nodes,
            self.num_hours,
        )

        # Convert to Python types
        return {
            'investment': np.array(jl_result.investment),
            'power': np.array(jl_result.power),
            'h2_production': np.array(jl_result.h2_production),
            'total_investment': float(jl_result.total_investment),
            'total_h2_produced': float(jl_result.total_h2_produced),
            'total_power_consumed': float(jl_result.total_power_consumed),
        }


class PrimaryEnergyAdapter:
    """
    Python adapter for the Julia PrimaryEnergy optimization model.

    Handles fuel supply chain and storage optimization with multi-scale
    temporal resolution.
    """

    def __init__(
        self,
        year: int,
        base_year: int,
        hours: int,
        num_nodes: int,
        fuels_config: Dict[str, Dict],
        non_electric_demand: Dict[str, Dict],
        infrastructure_config: Dict[str, Dict],
        transport_distances: List[List[float]],
        generators: List[Dict],
        fuels_definition: Dict[str, Dict],
        penalties_config: Dict[str, float],
        primary_energy_resolution: int = 24,
        investment_resolution: int = HOURS_STD_YEAR,
        discount_rate: float = 0.05,
        mode: str = "development",
        cumulative_capacities: Optional[Dict] = None,
        initial_storage_levels: Optional[Dict] = None,
        transport_routes: Optional[List[Dict]] = None,
        outage_schedule: Optional[list] = None,
        own_values: Optional[dict] = None,
        step_hours: int = 1,
        year_hour_offset: int = 0,
        scheduled_arrivals: Optional[Dict[str, np.ndarray]] = None,
        period_quota_carry: Optional[Dict[str, Dict[str, Any]]] = None,
        keep_steps: Optional[int] = None,
    ):
        """
        Initialize the PrimaryEnergy adapter.

        Args:
            year: Simulation year
            base_year: Base year for calculations
            hours: Total simulation hours
            num_nodes: Number of nodes
            fuels_config: Primary energy sources configuration
            non_electric_demand: Non-electric demand configuration
            infrastructure_config: Infrastructure configuration
            transport_distances: Distance matrix (legacy, used as fallback)
            generators: Generator configurations
            fuels_definition: Fuel definitions
            penalties_config: Penalty configuration
            primary_energy_resolution: Resolution for fuel planning (hours)
            investment_resolution: Resolution for investment decisions (hours)
            discount_rate: Discount rate for annualization
            mode: The run's ``simulation_mode`` ("development",
                "unit_commitment", "economic_dispatch"), not the dispatch
                formulation; "master" for the master's day model. In
                "development" each window ends with its tanks at least 10 % full.
            cumulative_capacities: Fuel storage/transport capacity built by the
                master: {"storage"|"transport": {fuel: {node or route: capacity}}}
            initial_storage_levels: Initial storage levels for carry-over
            transport_routes: Route-based fuel transport list (preferred over distance matrix)
            step_hours: Length of a time step (h)
            year_hour_offset: First hour of the window within the year; with
                step_hours it places periods in their month for the
                non-electric demand's seasonal factors
            scheduled_arrivals: Fuel shipped in an earlier window and still in
                transit, ``{fuel: array [node, step]}`` arriving in this
                window's steps (from the previous window's
                :meth:`get_in_transit_arrivals`)
            period_quota_carry: Quota of the primary period in progress at
                the window's start, left by the window before it (from its
                :meth:`get_period_quota_carry`); used when the window starts
                inside a period
            keep_steps: Steps of a rolling-horizon window that are committed
                (the next window solves the rest again): the tanks go back
                to their initial level by then too. Default: all steps
        """
        self.year = year
        self.base_year = base_year
        self.hours = hours
        self.num_nodes = num_nodes
        self.fuels_config = fuels_config
        self.non_electric_demand = non_electric_demand
        self.infrastructure_config = infrastructure_config
        self.transport_distances = transport_distances
        self.transport_routes = transport_routes or []
        self.outage_schedule = outage_schedule or []
        self.generators = generators
        self.fuels_definition = fuels_definition
        self.penalties_config = penalties_config
        self.own_values = own_values or {}
        self.primary_energy_resolution = primary_energy_resolution
        self.investment_resolution = investment_resolution
        self.discount_rate = discount_rate
        self.mode = mode
        self.cumulative_capacities = cumulative_capacities or {'storage': {}, 'transport': {}}
        self.initial_storage_levels = initial_storage_levels
        self.step_hours = step_hours
        self.year_hour_offset = year_hour_offset
        self.scheduled_arrivals = scheduled_arrivals or {}
        self.period_quota_carry = period_quota_carry or {}
        self.keep_steps = keep_steps

        self._jl_model = None
        self._jl_vars = None
        self._jl_input = None
        self._jl_temporal = None
        self._adjusted_prices = None

        # A fuel shortfall below the fuel price would be a cheaper fuel; the
        # model prices it at 10 × the fuel's price plus import cost at least
        # (fuel_shortage_penalty in primary_energy.jl)
        loss_pen = float(self.penalties_config.get('loss_of_fuel_supply', 100.0))
        max_fuel_cost = 0.0
        for fuel_name, fuel_cfg in self.fuels_config.items():
            fuel_def = self.fuels_definition.get(fuel_name, {})
            bp = float(fuel_def.get('price_base', 0.0))
            ic_list = fuel_cfg.get('import_cost', [0.0])
            max_ic = max(float(x) for x in ic_list) if ic_list else 0.0
            max_fuel_cost = max(max_fuel_cost, bp + max_ic)
        if loss_pen < max_fuel_cost:
            logger.debug(
                f"penalties.loss_of_fuel_supply ({loss_pen}) is below the dearest "
                f"fuel ({max_fuel_cost:.1f} per unit); fuel shortfalls are priced "
                f"at 10 x each fuel's price plus import cost instead")

        # Generator to fuel mapping (computed during initialization)
        self.generator_fuel_map = self._create_generator_fuel_map()

        logger.debug(f"PrimaryEnergyAdapter initialized: {hours}h, {num_nodes} nodes, {len(fuels_config)} fuels")
        logger.debug(f"PE generator_fuel_map: {self.generator_fuel_map}")
        for gi, gen in enumerate(self.generators):
            logger.debug(f"  PE gen_list[{gi}] → Julia {gi+1}: name={gen.get('name','?')}, fuel={gen.get('fuel','?')}")

    def _create_generator_fuel_map(self) -> Dict[int, tuple]:
        """Create mapping from generator index to fuel information."""
        fuel_map = {}

        for gen_idx, gen in enumerate(self.generators):
            fuel_id = gen.get('fuel')

            # Skip non-fuel generators
            if fuel_id in ['Sun', 'Wind', 'Water', 'OTEC', 'None', None]:
                continue

            if fuel_id in self.fuels_definition:
                fuel_def = self.fuels_definition[fuel_id]
                energy_content = fuel_def.get('energy_content') or 0.0
                # The one its system gives the fuel, in a merged run
                own = self.own_values.get("fuels", {}).get("energy_content", {}).get(fuel_id)
                if own is not None:
                    # A candidate of the master has no power yet, only a limit
                    energy_content = next(
                        (own[n] for key in ('rated_power', 'invest_max_power')
                         for n, p in enumerate(gen.get(key) or []) if p > 0), energy_content)

                if energy_content > 1e-6:
                    efficiency = _rated_efficiency(gen.get('eff_at_rated', [0.35]),
                                                   gen.get('rated_power'))

                    # MWh_e per physical fuel unit
                    mwhe_per_unit = efficiency * energy_content

                    fuel_map[gen_idx] = (fuel_id, mwhe_per_unit, energy_content, efficiency)

        return fuel_map

    def _create_julia_input(self) -> Any:
        """Create the Julia PrimaryEnergyInput struct."""
        ESFEX = get_esfex_module()
        jl = get_julia()

        n = self.num_nodes

        # Convert fuel configurations
        jl_fuels = jl_once(jl, "Vector{FuelConfig}")()
        for fuel_name, fuel_cfg in self.fuels_config.items():
            fuel_def = self.fuels_definition.get(fuel_name, {})

            # Scheduled fuel-source outages reuse FuelConfig's built-in
            # disruption window (start/end/availability, absolute horizon
            # hours). The PE model takes one window per source: the first
            # scheduled one that falls inside this model window.
            d_start = int(fuel_cfg.get('disruption_start_hour', 0))
            d_end = int(fuel_cfg.get('disruption_end_hour', 0))
            d_avail = float(fuel_cfg.get('disruption_availability', 1.0))
            win_lo = absolute_start_hour(self.year, self.base_year, self.year_hour_offset)
            win_hi = win_lo + int(self.hours) * max(1, int(self.step_hours))
            _spans = [
                (a, b, float(w[2]))
                for w in fuel_source_outage_windows(self.outage_schedule, fuel_name)
                for a, b in outage_window_spans(w, win_lo, win_hi)
            ]
            if _spans:
                d_start, d_end, d_avail = _spans[0]
                if len(_spans) > 1:
                    logger.warning(
                        "Fuel source %r has %d scheduled outages in hours %d–%d; "
                        "the primary-energy model applies one window per source "
                        "— using the first (%d–%d h).", fuel_name, len(_spans),
                        win_lo, win_hi, d_start, d_end,
                    )

            jl_fuel = ESFEX.FuelConfig(
                fuel_name,
                float(fuel_def.get('price_base', 0.0)),
                float(fuel_def.get('price_growth_rate', 0.0)),
                float(fuel_def.get('energy_content', 0.0)),
                # The fuel definition (fuels.<name>.emission_factor) carries the
                # factor; the source config has none, so this used to be 0.
                float(fuel_def.get('emission_factor', fuel_cfg.get('emission_factor', 0.0))),
                py_to_julia_vector(fuel_cfg.get('max_availability', [0.0] * n)),
                py_to_julia_vector(fuel_cfg.get('storage_capacity', [0.0] * n)),
                py_to_julia_vector(fuel_cfg.get('initial_storage_level', [0.5] * n)),
                float(fuel_cfg.get('min_storage_level', 0.0)),
                py_to_julia_vector(fuel_cfg.get('import_cost', [0.0] * n)),
                # Transport cost and losses are per route (fuel_transport_
                # routes); these fallbacks only feed Julia's distance-matrix
                # constructor, which the runner does not use
                0.0,
                0.0,
                float(fuel_cfg.get('transport_transit_days_per_100km', 0.0)),
                d_start,
                d_end,
                d_avail,
            )
            jl_once(jl, "push!")(jl_fuels, jl_fuel)

        # Convert infrastructure configurations
        jl_infra = jl_once(jl, "Dict{String, FuelInfrastructureConfig}")()
        for fuel_name, cfg in fuel_infrastructure_by_fuel(
                self.infrastructure_config, n, self.transport_routes).items():
            storage, transport = (
                py_to_julia_matrix(np.array(
                    [[site['cost'], site['room'], site['lifetime'], site['lead_time']]
                     for site in cfg[kind]], dtype=float).reshape(-1, 4))
                for kind in ('storage', 'transport'))
            jl_infra[fuel_name] = ESFEX.FuelInfrastructureConfig(
                cfg['transport_capacity'], cfg['efficiency'],
                cfg['max_hourly_dispatch_rate_fraction_of_capacity'], storage, transport)

        # Convert non-electric demand configurations
        jl_ne_demand = jl_once(jl, "Vector{NonElectricDemandConfig}")()
        for demand_key, demand_cfg in self.non_electric_demand.items():
            parts = demand_key.split('_')
            sector = parts[0]
            fuel = demand_cfg.get('fuel', "_".join(parts[1:]))

            # Monthly factors, relative to their mean (even when absent)
            seasonal = demand_cfg.get('seasonal_factors') or [1.0] * 12
            if len(seasonal) != 12:
                logger.warning(
                    "Non-electric demand %r: seasonal_factors needs 12 monthly values, "
                    "got %d; using an even profile.", demand_key, len(seasonal))
                seasonal = [1.0] * 12

            jl_ne = ESFEX.NonElectricDemandConfig(
                sector,
                fuel,
                py_to_julia_vector(demand_cfg.get('demand', [0.0] * n)),
                float(demand_cfg.get('growth_rate', 0.0)),
                py_to_julia_vector(seasonal),
            )
            jl_once(jl, "push!")(jl_ne_demand, jl_ne)

        # Convert generator fuel map
        jl_gen_map = jl_once(jl, "Dict{Int, Tuple{String, Float64, Float64, Float64}}")()
        for gen_idx, fuel_info in self.generator_fuel_map.items():
            fuel_name, mwhe_per_unit, energy_content, eff = fuel_info
            # Julia is 1-indexed
            jl_gen_map[gen_idx + 1] = (fuel_name, mwhe_per_unit, energy_content, eff)

        # Convert cumulative capacities
        # {kind: {fuel: {0-based node/route: capacity}}} -> 1-based for Julia
        jl_cumul = jl_once(jl, "Dict{String, Any}")()
        for kind in ("storage", "transport"):
            jl_kind = jl_once(jl, "Dict{String, Dict{Int, Float64}}")()
            for fuel_name, by_idx in (self.cumulative_capacities.get(kind) or {}).items():
                jl_idx = jl_once(jl, "Dict{Int, Float64}")()
                for idx, cap in by_idx.items():
                    jl_idx[int(idx) + 1] = float(cap)
                jl_kind[fuel_name] = jl_idx
            jl_cumul[kind] = jl_kind

        # Convert initial storage levels
        jl_initial_storage = jl_once(jl, "nothing")
        if self.initial_storage_levels:
            jl_initial_storage = jl_once(jl, "Dict{String, Vector{Float64}}")()
            for fuel_name, levels in self.initial_storage_levels.items():
                if isinstance(levels, dict):
                    # Convert {node_idx: level} dict to ordered list
                    max_idx = max(levels.keys()) if levels else -1
                    levels_list = [float(levels.get(i, 0.0)) for i in range(max_idx + 1)]
                    jl_initial_storage[fuel_name] = py_to_julia_vector(levels_list)
                else:
                    jl_initial_storage[fuel_name] = py_to_julia_vector(levels)

        # Fuel still in transit from the previous window: {fuel: [node, step]}
        jl_arrivals = jl_once(jl, "nothing")
        if self.scheduled_arrivals:
            jl_arrivals = jl_once(jl, "Dict{String, Matrix{Float64}}")()
            for fuel_name, arr in self.scheduled_arrivals.items():
                arr = np.asarray(arr, dtype=float)
                if arr.ndim == 2 and arr.size:
                    jl_arrivals[fuel_name] = py_to_julia_matrix(arr)

        # Quota of the period in progress left by the previous window:
        # {"supply": {fuel: [node]}, "transport": {fuel: [route]}}
        jl_carry = jl_once(jl, "nothing")
        if self.period_quota_carry:
            jl_carry = jl_once(jl, "Dict{String, Dict{String, Vector{Float64}}}")()
            for kind, by_fuel in self.period_quota_carry.items():
                jl_carry[kind] = jl_once(jl, "Dict{String, Vector{Float64}}")()
                for fuel_name, left in by_fuel.items():
                    jl_carry[kind][fuel_name] = py_to_julia_vector(
                        np.asarray(left, dtype=float).tolist())

        # Build generator rated_power dict for coupling optimization (skip zero-capacity nodes)
        jl_gen_rated = jl_once(jl, "Dict{Int, Vector{Float64}}")()
        for gen_idx in self.generator_fuel_map:
            gen = self.generators[gen_idx]
            rated = gen.get('rated_power', [0.0] * self.num_nodes)
            if isinstance(rated, (int, float)):
                rated = [rated] * self.num_nodes
            # Julia is 1-indexed
            jl_gen_rated[gen_idx + 1] = py_to_julia_vector(rated)

        # Build transport routes
        jl_routes = jl_once(jl, "Vector{TransportRoute}")()
        for i, rt in enumerate(self.transport_routes):
            missing = [k for k in ("from_node", "to_node", "distance_km") if rt.get(k) is None]
            if missing:
                raise ValueError(f"Fuel transport route {rt.get('route_id', i)!r} has no "
                                 f"{', '.join(missing)}")
            jl_fparams = jl_once(jl, "Dict{String, FuelRouteParams}")()
            for fuel_name, fp in rt.get("fuel_params", {}).items():
                jl_fparams[fuel_name] = ESFEX.FuelRouteParams(
                    float(fp.get("capacity", 0.0)),
                    float(fp.get("transport_cost", 0.0)),
                    float(fp.get("losses_fraction", 0.0)),
                )
            jl_route = ESFEX.TransportRoute(
                str(rt.get("route_id") or f"route_{i}"),
                int(rt["from_node"]) + 1,   # 0-indexed Python -> 1-indexed Julia
                int(rt["to_node"]) + 1,
                float(rt["distance_km"]),
                jl_fparams,
            )
            jl_once(jl, "push!")(jl_routes, jl_route)

        jl_input = ESFEX.PrimaryEnergyInput(
            self.year,
            self.base_year,
            self.num_nodes,
            self.hours,
            jl_fuels,
            jl_infra,
            jl_ne_demand,
            jl_routes,
            jl_gen_map,
            self.primary_energy_resolution,
            self.investment_resolution,
            self.discount_rate,
            float(self.penalties_config.get('loss_of_fuel_supply', 1000.0)),
            self.mode,
            jl_cumul,
            jl_initial_storage,
            jl_gen_rated,
            float(self.penalties_config.get('non_electric_demand_loss', 100.0)),
            int(self.step_hours),
            int(self.year_hour_offset),
            jl_arrivals,
            jl_carry,
            int(self.keep_steps or 0),
            _node_data(self.own_values),
        )

        return jl_input

    def create_variables(self, model: Any,
                         power_system: Optional[PowerSystemAdapter] = None):
        """
        Create primary energy variables in the model.

        Args:
            model: JuMP model to add variables to
            power_system: The built dispatch model this one is coupled to.
                Given, each fuel is modelled only at the nodes it reaches
                (its tanks, routes, units and non-electric demand): elsewhere
                its variables are all 0 at the optimum.
        """
        ESFEX = get_esfex_module()

        self._jl_model = model
        self._jl_input = self._create_julia_input()

        # The nodes of each dispatch unit, as the coupling places them
        generator_nodes = None
        if (power_system is not None and power_system._jl_vars is not None
                and power_system._jl_input is not None):
            generator_nodes = ESFEX.pe_generator_nodes(
                power_system._jl_vars, power_system._jl_input.network.bus_to_node)

        # Create model components
        self._jl_vars, self._jl_temporal, self._adjusted_prices = \
            ESFEX.create_primary_energy_model(
                model, self._jl_input, outage_masks=self._outage_masks(),
                generator_nodes=generator_nodes)

        logger.debug("PrimaryEnergy variables created")

    def _outage_masks(self) -> Any:
        """Scheduled tank and route outages of this window, for Julia.

        ``fuel_storage`` windows (``element_id`` = fuel, ``node`` = one node or
        None for all) give ``{fuel: [node × step]}``; ``fuel_route`` windows
        (``element_id`` = the route's ``route_id``, ``route_<i>`` for a route
        without one) give ``{route_id: [step]}``. Factors compound like the
        other outage masks (:func:`compile_outage_factor`).
        """
        jl = get_julia()
        out = jl_once(jl, "Dict{String, Any}")()
        win_lo = absolute_start_hour(self.year, self.base_year, self.year_hour_offset)
        res = max(1, int(self.step_hours))
        route_ids = {str(rt.get("route_id") or f"route_{i}")
                     for i, rt in enumerate(self.transport_routes)}
        tanks: dict[str, np.ndarray] = {}
        routes: dict[str, np.ndarray] = {}
        for ow in self.outage_schedule:
            if ow.element_type not in ("fuel_storage", "fuel_route"):
                continue
            fac = compile_outage_factor([outage_window_tuple(ow)], win_lo, self.hours, res)
            if np.all(fac >= 1.0):
                continue
            if ow.element_type == "fuel_storage":
                if ow.element_id not in self.fuels_config:
                    logger.warning("Outage window for fuel storage %r: no such fuel; "
                                   "ignored.", ow.element_id)
                    continue
                mask = tanks.setdefault(ow.element_id, np.ones((self.num_nodes, self.hours)))
                nodes = range(self.num_nodes) if ow.node is None else [ow.node]
                for n in nodes:
                    if 0 <= n < self.num_nodes:
                        mask[n] *= fac
            else:
                if ow.element_id not in route_ids:
                    logger.warning("Outage window for fuel route %r: no such route_id; "
                                   "ignored.", ow.element_id)
                    continue
                routes.setdefault(ow.element_id, np.ones(self.hours))
                routes[ow.element_id] *= fac
        if tanks:
            jl_tanks = jl_once(jl, "Dict{String, Matrix{Float64}}")()
            for fuel, mask in tanks.items():
                jl_tanks[fuel] = py_to_julia_matrix(mask)
            jl_once(jl, "setindex!")(out, jl_tanks, "fuel_storage")
        if routes:
            jl_routes = jl_once(jl, "Dict{String, Vector{Float64}}")()
            for rid, fac in routes.items():
                jl_routes[rid] = py_to_julia_vector(fac)
            jl_once(jl, "setindex!")(out, jl_routes, "fuel_route")
        return out

    def add_constraints(self, model: Any):
        """Add primary energy constraints (called by create_variables)."""
        # Constraints are added in create_primary_energy_model
        pass

    def get_objective_terms(self) -> Any:
        """Get objective function terms from the primary energy model."""
        ESFEX = get_esfex_module()

        if self._jl_vars is None:
            raise RuntimeError("Variables not created. Call create_variables() first.")

        return ESFEX.get_primary_energy_objective_terms(
            self._jl_vars,
            self._jl_input,
            self._jl_temporal,
            self._adjusted_prices,
        )

    def integrate_with_power_system(self, power_system: PowerSystemAdapter):
        """
        Integrate with a PowerSystem model.

        Args:
            power_system: PowerSystemAdapter instance
        """
        ESFEX = get_esfex_module()
        jl = get_julia()

        if self._jl_vars is None:
            raise RuntimeError("PrimaryEnergy variables not created.")

        if power_system._jl_vars is None:
            raise RuntimeError("PowerSystem variables not created.")

        try:
            # Add coupling constraints
            jl._pe_model = self._jl_model
            jl._pe_vars = self._jl_vars
            jl._ps_vars = power_system._jl_vars
            jl._pe_input = self._jl_input

            # Get temporal resolution for correct energy-to-fuel conversion.
            # When resolution_hours > 1, gen_output (MW) × resolution_hours = MWh per timestep.
            res_hours = 1.0
            if hasattr(power_system, 'esfex_config') and power_system.esfex_config:
                temporal = getattr(power_system.esfex_config, 'temporal', None)
                if temporal:
                    res_hours = float(getattr(temporal, 'resolution_hours', 1))
            jl._pe_resolution_hours = res_hours

            # Pass bus_to_node mapping so PE (node-indexed) can couple
            # with PS (bus-indexed) when num_buses > num_nodes, and the
            # electrolyzers whose hydrogen fills the Hydrogen tank.
            if power_system._jl_input is not None:
                jl._ps_input = power_system._jl_input
                jl.seval("""
                couple_primary_energy_to_power_system!(
                    _pe_model, _pe_vars, _ps_vars, _pe_input;
                    bus_to_node = _ps_input.network.bus_to_node,
                    resolution_hours = _pe_resolution_hours,
                    generators = _ps_input.generators,
                    electrolyzers = _ps_input.electrolyzers
                )
                """)
            else:
                jl.seval("""
                couple_primary_energy_to_power_system!(
                    _pe_model, _pe_vars, _ps_vars, _pe_input;
                    resolution_hours = _pe_resolution_hours
                )
                """)

            # get_objective_terms returns a Dict so each PE sub-cost is both summed
            # into the objective AND merged into model.ext[:cost_expressions]; the
            # merge is what makes PE appear in the granular breakdown rather than
            # only inside `total`.
            pe_cost_terms = self.get_objective_terms()
            jl._pe_costs_dict = pe_cost_terms
            jl._ps_model = self._jl_model
            # In a `let`: at top level the objective and @objective's
            # temporaries became globals of Main, new ones every window, each
            # holding its window's model (0.3 GB a window in one case: a year of
            # rolling horizon ran out of memory)
            jl_once(jl, "using JuMP")
            jl.seval("""
            let pe_sum = isempty(_pe_costs_dict) ? JuMP.AffExpr(0.0) : sum(values(_pe_costs_dict))
                current_obj = JuMP.objective_function(_ps_model)
                JuMP.@objective(_ps_model, Min, current_obj + pe_sum)
                if haskey(_ps_model.ext, :cost_expressions)
                    for (k, v) in _pe_costs_dict
                        _ps_model.ext[:cost_expressions][k] = v
                    end
                end
            end
            """)
        finally:
            # The window's model is no longer needed from Main, where a
            # global would keep it alive (also when the coupling fails)
            jl.seval("global _pe_model = nothing; global _ps_model = nothing; "
                     "global _pe_vars = nothing; global _ps_vars = nothing; "
                     "global _pe_input = nothing; global _ps_input = nothing; "
                     "global _pe_costs_dict = nothing")

        logger.debug("PrimaryEnergy integrated with PowerSystem")

    def get_results(self, keep_steps: Optional[int] = None) -> Dict[str, Any]:
        """
        Get primary energy results after solving.

        Args:
            keep_steps: Committed steps of a rolling-horizon window; the cost
                totals cover only those (the fuel bought and shipped in
                them). Default: all steps.

        Returns:
            Dictionary with solution values (``total_fuel_cost``,
            ``total_transport_cost``, ``total_loss_penalty`` in $;
            ``fuel_for_power``: ``{generator index (0-based): [node x step]}``,
            the fuel each coupled unit burns per step; ``step_series``: the
            per-period quantities (``total_fuel_supply``,
            ``total_ne_demand_satisfied``, ``total_loss_of_supply``,
            ``total_arrival_overflow``: ``{fuel: [step]}``; ``transport_flows``:
            ``{fuel: [route x step]}``) step by step, for joining the
            committed steps of rolling-horizon windows)
        """
        ESFEX = get_esfex_module()

        if self._jl_model is None:
            raise RuntimeError("Model not built.")

        keep = self.hours if keep_steps is None else max(1, min(int(keep_steps), self.hours))
        jl_result = ESFEX.extract_primary_energy_solution(
            self._jl_model,
            self._jl_vars,
            self._jl_input,
            self._jl_temporal,
            keep=keep,
        )
        hourly = ESFEX.extract_hourly_results(self._jl_vars, self._jl_input, self._jl_temporal)

        # Convert to Python types
        return {
            'transport_investments': {k: np.array(v) for k, v in jl_result.transport_investments.items()},
            'storage_investments': {k: np.array(v) for k, v in jl_result.storage_investments.items()},
            'total_fuel_supply': {k: np.array(v) for k, v in jl_result.total_fuel_supply.items()},
            'total_ne_demand_satisfied': {k: np.array(v) for k, v in jl_result.total_ne_demand_satisfied.items()},
            'total_loss_of_supply': {k: np.array(v) for k, v in jl_result.total_loss_of_supply.items()},
            'total_arrival_overflow': {k: np.array(v) for k, v in jl_result.total_arrival_overflow.items()},
            'final_storage_levels': {k: np.array(v) for k, v in jl_result.final_storage_levels.items()},
            'transport_flows': {k: np.array(v) for k, v in jl_result.transport_flows.items()},
            'total_fuel_cost': float(jl_result.total_fuel_cost),
            'total_transport_cost': float(jl_result.total_transport_cost),
            'total_loss_penalty': float(jl_result.total_loss_penalty),
            'fuel_for_power': {
                int(g) - 1: np.array(m, dtype=float)
                for g, m in hourly["fuel_for_power_hourly"].items()
            },
            'step_series': {
                str(key): {str(f): np.array(v, dtype=float) for f, v in series.items()}
                for key, series in hourly["step_series"].items()
            },
        }

    def get_debug_info(self) -> Dict[str, Any]:
        """Extract detailed PE solution values for debugging."""
        jl = get_julia()
        info = {}
        try:
            # fuel_for_power_hourly: gen_idx → [node, hour]
            for gen_idx_jl in self._jl_vars.fuel_for_power_hourly:
                gen_idx = int(gen_idx_jl)
                mat = self._jl_vars.fuel_for_power_hourly[gen_idx_jl]
                total = float(jl_once(jl, "m -> sum(JuMP.value.(m))")(mat))
                info[f'fuel_for_power_gen{gen_idx}'] = total

            # fuel_supply_periodic: fuel → [node, period]
            for fuel_jl in self._jl_vars.fuel_supply_periodic:
                fuel = str(fuel_jl)
                mat = self._jl_vars.fuel_supply_periodic[fuel_jl]
                total = float(jl_once(jl, "m -> sum(JuMP.value.(m))")(mat))
                info[f'supply_periodic_{fuel}'] = total

            # hourly loss: hr_loss_supply
            if hasattr(self._jl_vars, 'fuel_loss_of_supply_hourly'):
                for fuel_jl in self._jl_vars.fuel_loss_of_supply_hourly:
                    fuel = str(fuel_jl)
                    mat = self._jl_vars.fuel_loss_of_supply_hourly[fuel_jl]
                    total = float(jl_once(jl, "m -> sum(JuMP.value.(m))")(mat))
                    info[f'loss_hourly_{fuel}'] = total

            # storage_in, storage_out hourly
            if hasattr(self._jl_vars, 'fuel_storage_in_hourly'):
                for fuel_jl in self._jl_vars.fuel_storage_in_hourly:
                    fuel = str(fuel_jl)
                    mat = self._jl_vars.fuel_storage_in_hourly[fuel_jl]
                    total = float(jl_once(jl, "m -> sum(JuMP.value.(m))")(mat))
                    info[f'storage_in_{fuel}'] = total

            if hasattr(self._jl_vars, 'fuel_storage_out_hourly'):
                for fuel_jl in self._jl_vars.fuel_storage_out_hourly:
                    fuel = str(fuel_jl)
                    mat = self._jl_vars.fuel_storage_out_hourly[fuel_jl]
                    total = float(jl_once(jl, "m -> sum(JuMP.value.(m))")(mat))
                    info[f'storage_out_{fuel}'] = total

        except Exception as e:
            info['debug_error'] = str(e)
        return info

    def get_in_transit_arrivals(self, step: Optional[int] = None) -> Dict[str, np.ndarray]:
        """Fuel still in transit after *step* timesteps, for the next window.

        Shipments that left in steps 1..*step* (default: the whole window)
        and arrive later, plus scheduled arrivals of this window due after
        *step*. Pass the result as the next window's ``scheduled_arrivals``,
        alongside :meth:`get_final_storage_levels` with the same *step*.

        Returns:
            ``{fuel: array [node, s]}``: quantity reaching the node's tank in
            step s of the next window (net of transport losses).
        """
        ESFEX = get_esfex_module()
        k = self.hours if step is None else min(int(step), self.hours)
        jl_out = ESFEX.in_transit_arrivals(
            self._jl_vars, self._jl_input, self._jl_temporal, k)
        return {str(f): np.array(m, dtype=float) for f, m in jl_out.items()}

    def get_period_quota_carry(self, step: Optional[int] = None) -> Dict[str, Dict[str, np.ndarray]]:
        """Quota of the primary period in progress after *step* timesteps.

        What the sources could still supply and the routes still carry in
        the period that the next window starts inside, given what this
        window bought and shipped in its first *step* timesteps (negative
        when it used the quota of the period's later steps). Pass the result
        as the next window's ``period_quota_carry``, alongside
        :meth:`get_final_storage_levels` with the same *step*.

        Returns:
            ``{"supply": {fuel: [node]}, "transport": {fuel: [route]}}``;
            empty when *step* ends a period.
        """
        ESFEX = get_esfex_module()
        k = self.hours if step is None else min(int(step), self.hours)
        jl_out = ESFEX.period_quota_carry(
            self._jl_model, self._jl_vars, self._jl_input, self._jl_temporal, k)
        return {str(kind): {str(f): np.array(v, dtype=float) for f, v in by_fuel.items()}
                for kind, by_fuel in jl_out.items()}

    def get_final_storage_levels(self, step: Optional[int] = None) -> Dict[str, Dict[int, float]]:
        """
        Get the tank levels for carry-over to the next window.

        Uses the tank level after *step* timesteps (default: the whole
        window, t=hours+1). Rolling horizons pass the committed steps, where
        the next window starts.

        Returns:
            Dictionary with {fuel_id: {node_idx: level}}
        """
        ESFEX = get_esfex_module()
        k = self.hours if step is None else min(int(step), self.hours)
        # One call for all tanks (one per tank took 1.5 s a window in one case)
        jl_levels = ESFEX.final_storage_levels(self._jl_vars, k)
        return {str(fuel): {n: float(v) for n, v in enumerate(np.asarray(levels, dtype=float))}
                for fuel, levels in jl_levels.items()}
