"""
ESFEX Simulation Runner.

Main entry point for running ESFEX optimization simulations.
Manages the complete simulation workflow including:
- Master Problem solution for capacity expansion planning
- Year-by-year operational dispatch with rolling horizon
- Primary energy integration
- Results collection and HDF5 export
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gc
import hashlib
import logging
import math
import os
import time
from copy import deepcopy
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable, Optional, Dict, List, Tuple, Union

import sys

import numpy as np
import pandas as pd
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn, TimeRemainingColumn

from esfex.config.schema import (
    CostCurveConfig,
    ESFEXConfig,
    SystemConfig,
    fuel_price_factor,
    is_committed_unit,
)
from esfex.config.solver import linear_solver
from esfex.bridge.adapters import (
    MasterProblemAdapter,
    PowerSystemAdapter,
    PrimaryEnergyAdapter,
    reset_run_warnings,
)
from esfex.bridge.converters import (
    OPERATING_BUDGET_COSTS,
    StaticConversions,
    battery_availability_key,
    battery_technology_availability_key,
    transformer_bus_pairs,
)
from esfex.models.financial_analysis import annuity_factor, attr_builds, within_life
from esfex.models.ev import (
    aggregate_ev_profiles,
    fleet_growth_factor,
    generate_ev_profiles,
    generate_v2g_availability,
)
from esfex.api._common import ApiError
from esfex.io import ac_verification
from esfex.io.checkpoint import PHASE_COMPLETE, PHASE_DISPATCH, PHASE_MASTER, ResumeError
from esfex.io.demand import _read_tabular, read_hourly_table, sector_shares
from esfex.utils import aggregate_demand_to_resolution
from esfex.utils.per_unit import derived_reactance_pu, line_reactance_pu, system_s_base
from esfex.utils.profiles import columnwise, uniform_column, uniform_profile, with_nodes
from esfex.utils.temporal import (
    DEFAULT_RUN_YEARS,
    HOURS_STD_YEAR,
    aggregate_to_resolution,
    drop_leap_days,
    hours_for_year,
    model_time_index,
    parse_date_start,
)
from esfex.zones import expand_config_with_zones


logger = logging.getLogger(__name__)
# Force UTF-8 output to avoid cp1252 UnicodeEncodeError on Windows
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
console = Console(force_terminal=True)


def _node_link_impedances(lines, buses, dc_config, s_base_mva,
                          transformers=()) -> dict[tuple[int, int], tuple[float, float]]:
    """Equivalent series (R, X) in p.u. of the bus-level lines between each node pair.

    The master problem joins nodes with one synthetic link per pair; this gives
    that link the impedance of the lines it stands for. Parallel lines share a
    flow F in proportion to 1/X: the equivalent reactance is 1 / Σ 1/X_k, and
    the loss F² Σ R_k s_k² with s_k = (1/X_k)/Σ 1/X gives the equivalent R.
    R and X are those of each whole line (all its circuits), as in the
    dispatch network. A transformer whose ends sit in two nodes joins them
    too, with the R and X the bridge gives it (convert_transformer_data).
    """
    by_pair: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for line in lines:
        a, b = _node_pair(line, buses)
        if a == b:
            continue
        x = line_reactance_pu(line, line.length_km, dc_config, s_base_mva)
        by_pair.setdefault((a, b), []).append((line.resistance_pu or 0.0, x))
    for tr in transformers:
        a, b = _node_pair(tr, buses)
        if a == b:
            continue
        z = float(tr.impedance_pu)
        r = tr.resistance_pu if tr.resistance_pu is not None else tr.losses_fraction * z
        x = math.sqrt(max(z * z - r * r, 1e-12))
        by_pair.setdefault((a, b), []).append((r, x))
    result = {}
    for pair, rx in by_pair.items():
        total_b = sum(1.0 / x for _, x in rx)
        result[pair] = (sum(r * ((1.0 / x) / total_b) ** 2 for r, x in rx), 1.0 / total_b)
    return result


def _reservoir_investment_key(key: str) -> Optional[tuple[int, int]]:
    """``(generator, master location)`` (0-based) of a
    ``reservoir_investment_{g}_{n}`` investment key; ``None`` for any other key."""
    prefix = "reservoir_investment_"
    if not key.startswith(prefix):
        return None
    g, _, n = key[len(prefix):].partition("_")
    if not (g.isdigit() and n.isdigit()):
        return None
    return int(g), int(n)


def _converter_investment_key(key: str) -> tuple[Optional[str], int]:
    """``("acdc" | "freq", index)`` of a ``converter_investment_{kind}_{c}``
    investment key; ``(None, -1)`` for any other key."""
    prefix = "converter_investment_"
    if not key.startswith(prefix):
        return None, -1
    kind, _, idx = key[len(prefix):].partition("_")
    if kind not in ("acdc", "freq") or not idx.isdigit():
        return None, -1
    return kind, int(idx)


def _dc_link_resistances(lines, buses) -> dict[tuple[int, int], float]:
    """Equivalent resistance (p.u.) of the DC lines between each node pair.

    Their flows are free, so parallel lines share a flow in the way that
    loses least, in proportion to 1/R: the equivalent is 1 / Σ 1/R_k, and 0
    when one of them has no resistance.
    """
    by_pair: dict[tuple[int, int], list[float]] = {}
    for line in lines:
        by_pair.setdefault(_node_pair(line, buses), []).append(line.resistance_pu or 0.0)
    return {pair: 1.0 / sum(1.0 / r for r in rs) if min(rs) > 0 else 0.0
            for pair, rs in by_pair.items()}


def _branch_nodes(line, buses) -> tuple[int, int]:
    """The nodes a line goes from and to: those of its buses, or its own when
    it names none."""
    a = buses[line.from_bus].parent_node if line.from_bus is not None and line.from_bus < len(buses) else line.from_node
    b = buses[line.to_bus].parent_node if line.to_bus is not None and line.to_bus < len(buses) else line.to_node
    return a, b


def _node_pair(line, buses) -> tuple[int, int]:
    """The two nodes a line joins, in ascending order."""
    a, b = _branch_nodes(line, buses)
    return min(a, b), max(a, b)


def _link_investment(links, offsets: dict[str, int]) -> dict[tuple[int, int], tuple[float, float, int]]:
    """Investment cost ($/MW), limit (MW) and construction time (years) of
    the merged node pairs ``(i, j)``, ``i < j``, that electrical inter-system
    links join.

    They are the link's own, whatever its two nodes allow their other lines.
    The master decides one amount per node pair: links that join the same
    pair add their limits, and take the highest cost and the longest
    construction of those that can grow.
    """
    acc: dict[tuple[int, int], list[tuple[float, float, int]]] = {}
    for link in links:
        if len(link.systems) < 2 or any(s not in offsets for s in link.systems[:2]):
            continue
        sa, sb = link.systems[0], link.systems[1]
        for idx, (na, nb) in enumerate(link.connections):
            ga, gb = offsets[sa] + na, offsets[sb] + nb
            cost = float(link.investment_cost_per_mw[idx]) if idx < len(link.investment_cost_per_mw) else 0.0
            room = float(link.max_investment_mw[idx]) if idx < len(link.max_investment_mw) else 0.0
            lead = int(link.lead_time[idx]) if idx < len(link.lead_time) else 0
            acc.setdefault((min(ga, gb), max(ga, gb)), []).append((cost, max(room, 0.0), lead))
            if room > 0 and cost <= 0:
                logger.warning(
                    f"Inter-system link {sa}-{sb} (nodes {na}-{nb}) can grow {room:g} MW at no "
                    f"cost: set its investment_cost_per_MW.")
    out: dict[tuple[int, int], tuple[float, float, int]] = {}
    for pair, entries in acc.items():
        costs = {c for c, room, _ in entries if room > 0}
        if len(costs) > 1:
            logger.warning(
                f"{len(entries)} inter-system links join merged nodes {pair[0]} and {pair[1]} at "
                f"different investment costs ({min(costs):g} to {max(costs):g} $/MW): the master "
                f"decides one amount for the pair, at the highest.")
        out[pair] = (max(costs, default=0.0), sum(room for _, room, _ in entries),
                     max((lead for _, room, lead in entries if room > 0), default=0))
    return out


def _link_flow_costs(links, offsets: dict[str, int]) -> dict[tuple[int, int], dict]:
    """Flow cost of the master's node links that stand for inter-system links.

    An electrical inter-system link costs ``distance_km × cost_per_mw_km``
    per MWh it carries. The master joins each pair of merged nodes
    ``(i, j)``, ``i < j``, with one link: it gets the links' mean length and
    a cost per MW·km that gives their mean cost per MWh (weighted by their
    existing capacity), as ``{"length_km": …, "cost_per_mw_km": …}``.
    """
    def _at(seq, idx):
        return float(seq[idx]) if idx < len(seq) and seq[idx] is not None else 0.0

    acc: dict[tuple[int, int], list[float]] = {}
    for link in links:
        if len(link.systems) < 2:
            continue
        sa, sb = link.systems[0], link.systems[1]
        if sa not in offsets or sb not in offsets:
            continue
        for idx, (na, nb) in enumerate(link.connections):
            ga, gb = offsets[sa] + na, offsets[sb] + nb
            dist, cost = _at(link.distance_km, idx), _at(link.cost_per_mw_km, idx)
            w = max(_at(link.existing_capacity_mw, idx), 1e-6)
            a = acc.setdefault((min(ga, gb), max(ga, gb)), [0.0, 0.0, 0.0])
            a[0] += w
            a[1] += w * dist
            a[2] += w * dist * cost
    out: dict[tuple[int, int], dict] = {}
    for pair, (w, wd, wdc) in acc.items():
        if wd > 0 and wdc > 0:
            out[pair] = {"length_km": wd / w, "cost_per_mw_km": wdc / wd}
    return out


# System settings copied to a merged run from its first system: those that no
# model reads (the frequency analysis takes them from each system's own
# config, so a 50 Hz + 60 Hz merge keeps both), and those that change results
_FREQUENCY_SCALARS = (
    "frequency_nominal", "frequency_nadir_limit", "rocof_limit", "load_damping")
_BASE_SCALARS = (
    "reserve_margin", "reserve_static_default_ratio",
    "operating_reserve", "planning_reserve",
    "dynamic_reserve_contribution", "soc_end_tolerance",
    "min_cycling_ratio", "min_cycling_period_days",
    "demand_shift_cost_rate",
    "npv_annual_return_rate", "npv_retirement",
    "npv_retirement_max_iterations", "npv_retirement_threshold",
    "discount_rate", "base_lcoe", "life_extension_cost_factor", "criticality_penalties",
    "inertia_limit_threshold", "power_flow_mode", "dc_power_flow", "ac_power_flow",
    "rooftop_solar_emission_reduction", "stochastic_scenarios",
)


def _warn_shared_settings(names: list[str], systems: list) -> None:
    """Say which settings a merged run has once while its systems set them
    differently, and whose value it uses: the first system's, or for a
    sector of ``electric_demand`` the last one's that has it."""
    kept = [f"{key} (of {names[0]!r})" for key in _BASE_SCALARS
            if any(getattr(s, key) != getattr(systems[0], key) for s in systems[1:])]
    for block, which in (("ev_categories", 0), ("base_patterns", 0), ("electric_demand", -1)):
        by_key: dict[str, list] = {}
        for name, s in zip(names, systems):
            for key, value in (getattr(s, block) or {}).items():
                by_key.setdefault(key, []).append((name, value))
        kept += [f"{block}.{key} (of {values[which][0]!r})" for key, values in by_key.items()
                 if any(v != values[0][1] for _, v in values)]
    if kept:
        logger.warning("The systems are solved together with one value of these settings, "
                       "which they set differently: " + ", ".join(kept))


def _derated_by_risk(unit) -> bool:
    """Whether *unit* has a risk coefficient below 1 at a node where it has
    capacity or may be built: the Studio writes 0 at every other node."""
    risk = unit.risk_coefficient or [1.0]
    powers = [getattr(unit, key, None) or [0.0] for key in ("rated_power", "invest_max_power")]
    nodes = max(map(len, [risk, *powers]))

    def per_node(values, missing):      # one value holds at every node
        return values * nodes if len(values) == 1 else values + [missing] * (nodes - len(values))

    return any(r < 1.0 and max(p) > 0.0 for r, *p in
               zip(per_node(risk, 1.0), *(per_node(p, 0.0) for p in powers)))


def _warn_adequacy_off(systems: dict, master_cfg) -> None:
    """Say which settings the plan does not read because the capacity adequacy
    rule is off (``planning_reserve``, the default): a risk coefficient below
    1, the firm hours of the batteries, and a ``reserve_margin`` written in a
    configuration that says nothing about the rule."""
    for name, s in systems.items():
        if s.planning_reserve:
            continue
        unread = []
        if "reserve_margin" in s.model_fields_set and "planning_reserve" not in s.model_fields_set:
            unread.append("reserve_margin")
        units = [u for block in (s.generators, s.batteries, s.technologies, s.battery_technologies)
                 for u in (block or {}).values()]
        at_risk = sum(map(_derated_by_risk, units))
        if at_risk:
            unread.append(f"risk_coefficient ({at_risk} units below 1)")
        if getattr(master_cfg, "storage_firm_hours", None):
            unread.append("master_problem.storage_firm_hours")
        if unread:
            logger.warning(f"{name}: the plan does not read {', '.join(unread)}: only the capacity "
                           "adequacy rule does, and it is off (planning_reserve: true requires "
                           "it)")


def _check_fuel_link_units(links, systems: dict) -> None:
    """A fuel route between two systems carries units of its fuel: both must
    measure it in the same one."""
    for link in links:
        if link.link_type != "fuel_route" or len(link.systems) < 2 or not link.fuel:
            continue
        units = {name: systems[name].fuels[link.fuel].unit for name in link.systems[:2]
                 if name in systems and link.fuel in systems[name].fuels}
        if len(set(units.values())) > 1:
            raise ValueError(
                f"Fuel-route link {'-'.join(link.systems[:2])}: {link.fuel} is measured in "
                + " and in ".join(f"{unit!r} in {name}" for name, unit in units.items())
                + "; give the fuel the same unit in both systems")


def _fuel_link_routes(links, offsets: dict[str, int]) -> list[dict]:
    """Primary-energy transport routes for the ``fuel_route`` inter-system links.

    Each connection of a fuel link joins two merged (global) nodes. Like a
    GUI fuel route it becomes two one-way routes, ``…_fwd`` and ``…_rev``,
    for the link's fuel: route capacity = ``existing_capacity_MW`` (fuel
    units/day), ``transport_cost`` = ``cost_per_mw_km`` ($/unit/km),
    ``losses_fraction`` = ``loss_factor`` (per 100 km). Capacity investment
    on the route follows the fuel's ``fuel_infrastructure``, so the link's
    ``max_investment_MW`` / ``investment_cost_per_MW`` are not used.

    Route ids are ``link{k}_{A}_{B}_{fuel}_{i}_fwd|rev``, with ``k`` the
    link's position in ``systems_links`` and ``i`` the connection, so two
    fuel links between the same systems (e.g. Diesel and LNG) keep apart.
    """
    def _at(seq, idx, default=0.0):
        return float(seq[idx]) if idx < len(seq) and seq[idx] is not None else default

    routes: list[dict] = []
    for pos, link in enumerate(links):
        if link.link_type != "fuel_route" or len(link.systems) < 2:
            continue
        sa, sb = link.systems[0], link.systems[1]
        if sa not in offsets or sb not in offsets:
            continue
        if not link.fuel:
            logger.warning(f"Fuel-route link {sa}-{sb} has no fuel; it is ignored.")
            continue
        if any(link.max_investment_mw) or any(link.investment_cost_per_mw):
            logger.warning(
                f"Fuel-route link {sa}-{sb}: max_investment_MW / investment_cost_per_MW "
                f"are not used; route investment follows fuel_infrastructure.{link.fuel}.")
        for idx, (na, nb) in enumerate(link.connections):
            ga, gb = offsets[sa] + na, offsets[sb] + nb
            params = {link.fuel: {
                "capacity": _at(link.existing_capacity_mw, idx),
                "transport_cost": _at(link.cost_per_mw_km, idx),
                "losses_fraction": _at(link.loss_factor, idx),
            }}
            dist = _at(link.distance_km, idx)
            for suffix, frm, to in (("fwd", ga, gb), ("rev", gb, ga)):
                routes.append({
                    "route_id": f"link{pos}_{sa}_{sb}_{link.fuel}_{idx}_{suffix}",
                    "from_node": frm,
                    "to_node": to,
                    "distance_km": dist,
                    "fuel_params": {f: dict(p) for f, p in params.items()},
                })
    return routes


def _merged_investment_budget(systems) -> Optional[float]:
    """The annual investment budget of systems merged into one master: the
    sum of theirs. A system without one (``max_annual_investment: null``)
    can build without limit, so neither has the merged master (with a
    warning when the others set one)."""
    budgets = [s.max_annual_investment for s in systems]
    if any(b is None for b in budgets):
        if any(b is not None for b in budgets):
            logger.warning(
                "max_annual_investment is null (no budget) for %s; the merged "
                "master has one budget over every system, so none is applied "
                "(the budgets of %s are not).",
                ", ".join(s.name for s, b in zip(systems, budgets) if b is None),
                ", ".join(s.name for s, b in zip(systems, budgets) if b is not None))
        return None
    return float(sum(budgets))


def _merged_operating_budget(systems) -> Optional[float]:
    """The operating budget of systems merged into one dispatch: the sum of
    theirs when every system sets ``max_annual_operating_cost``. The merged
    dispatch has one budget over all their spending, so when only some set
    one, none is applied (with a warning)."""
    budgets = [s.max_annual_operating_cost for s in systems]
    if all(b is None for b in budgets):
        return None
    if any(b is None for b in budgets):
        logger.warning(
            "max_annual_operating_cost is set for %s but not for %s; the merged "
            "dispatch has one operating budget over every system, so none is "
            "applied. Set it for every system (or none).",
            ", ".join(s.name for s, b in zip(systems, budgets) if b is not None),
            ", ".join(s.name for s, b in zip(systems, budgets) if b is None))
        return None
    return float(sum(budgets))


def _merged_budget_scope(systems) -> str:
    """The merged master's ``budget_scope``: the first system's (a warning
    when the systems differ; the merged master has one budget)."""
    scopes = [s.budget_scope for s in systems]
    if len(set(scopes)) > 1:
        logger.warning(
            "The systems set different budget_scope values (%s); the merged "
            "master has one budget and uses %r.",
            ", ".join(f"{s.name}: {s.budget_scope}" for s in systems), scopes[0])
    return scopes[0]


def operating_spend(breakdown: Optional[dict]) -> float:
    """What a dispatch window spent for the operating budget
    (``max_annual_operating_cost``), from its cost breakdown: the money it
    paid (fuel, maintenance, start-ups, fixed O&M, electrolyzer, converter
    and line-flow costs, primary-energy fuel bought and transported; the
    Julia ``OPERATING_BUDGET_COSTS``), no modelling penalty."""
    if not breakdown:
        return 0.0
    return float(sum(breakdown.get(k, 0.0) for k in OPERATING_BUDGET_COSTS))


def schedule_level_at(levels: np.ndarray, step_hours: float, hour: float) -> np.ndarray:
    """Level of a mid-term schedule at ``hour`` of the year.

    ``levels`` holds the schedule on its last axis: the level at the start
    of each step of ``step_hours`` hours, then the level at the end of the
    year. Between two points the level is interpolated linearly; past the
    last point it is the last level.
    """
    levels = np.asarray(levels, dtype=float)
    last = levels.shape[-1] - 1
    position = min(max(float(hour) / float(step_hours), 0.0), float(last))
    k = min(int(np.floor(position)), max(last - 1, 0))
    share = position - k
    if last == 0:
        return levels[..., 0].copy()
    return (1.0 - share) * levels[..., k] + share * levels[..., k + 1]


def window_share(left: float, part: float, rest: float) -> float:
    """A rolling window's share of what is left of a year's allowance:
    *left* × the *part* of a quantity the window's committed steps hold over
    what the *rest* of the year holds of it (from the window's start), so a
    window that uses less leaves more to the next ones. All that is left
    when the rest of the year holds none. Never negative."""
    left = max(left, 0.0)
    if rest <= 0:
        return left
    return left * min(1.0, max(part, 0.0) / rest)


def window_operating_budget(budget_left: float, window_demand: float,
                            remaining_demand: float) -> float:
    """A rolling window's share of the year's operating budget in a year
    without a mid-term schedule of it (``YearStock``): what is left of it ×
    the demand of the window's committed steps over the demand of the rest
    of the year (from the window's start), so a window that spends less
    leaves more to the next ones. Never negative."""
    return window_share(budget_left, window_demand, remaining_demand)


@dataclass
class RECap:
    """A system's RE growth cap in a year's dispatch
    (``max_annual_increment``): its nodes (0-based), the renewable
    generation over demand the year may reach (*share*) and the share of
    the year before it is measured from (*anchor*): the dispatch's
    (*anchor_from* ``"dispatch"``) or, for a year whose previous one was
    not dispatched, the master plan's (``"plan"``)."""
    system: str
    nodes: list
    share: float
    anchor: float
    anchor_from: str


@dataclass
class YearStock:
    """An allowance of a dispatch year its rolling windows draw from (the
    renewable energy of a growth cap, MWh; the operating budget, $): what
    they *left* of it and what the year's mid-term schedule uses of it from
    each step on (*reserved_from*; zero without a schedule)."""
    left: float
    reserved_from: np.ndarray

    @classmethod
    def over_steps(cls, allowance: float, steps: int) -> "YearStock":
        """The *allowance* of a year of *steps* steps, no schedule yet."""
        return cls(float(allowance), np.zeros(int(steps) + 1))

    def follow(self, use: np.ndarray, steps_each: int) -> None:
        """Take the year's mid-term schedule: what each of its steps uses
        of the allowance (*use*), each as long as *steps_each* steps of the
        dispatch, spread evenly over them."""
        steps = len(self.reserved_from) - 1
        each = max(1, int(steps_each))
        per_step = np.repeat(np.maximum(np.asarray(use, dtype=float), 0.0) / each, each)[:steps]
        per_step = np.concatenate([per_step, np.zeros(steps - len(per_step))])
        self.reserved_from = np.concatenate([np.cumsum(per_step[::-1])[::-1], [0.0]])

    def window(self, end: int) -> float:
        """What the steps of a window up to step *end* may use (the end of
        its committed steps, or of its look-ahead): what is left of the
        year's allowance less what the schedule uses in the steps after it,
        so the window gets there with at least that (as a reservoir ends
        at or above its scheduled level). Without a schedule, all that is
        left. Never negative."""
        end = min(max(int(end), 0), len(self.reserved_from) - 1)
        return max(self.left - float(self.reserved_from[end]), 0.0)

    def take(self, used: float, over: float = 0.0) -> None:
        """Count what a window's committed steps *used* and the part of it
        its row could not hold (*over*: already penalised, it stays in the
        stock, so the next windows do not pay it again)."""
        self.left -= used - over


@dataclass
class YearRECap(YearStock):
    """A system's growth cap over a dispatch year, a :class:`YearStock` of
    the renewable energy the cap allows it (MWh): its demand, that
    allowance, and what the windows' committed steps used, and used above
    what they could."""
    cap: Optional[RECap] = None
    demand: float = 0.0
    allowance: float = 0.0
    used: float = 0.0
    over: float = 0.0

    @classmethod
    def of(cls, cap: RECap, demand: np.ndarray, step_hours: float) -> "YearRECap":
        """The year's cap of *cap*'s system from the year's *demand*
        (steps × nodes, MW): its share of the system's demand."""
        need = np.asarray(demand, dtype=float)[:, cap.nodes].sum(axis=1)
        total = float(need.sum()) * step_hours
        return cls(left=cap.share * total, reserved_from=np.zeros(len(need) + 1),
                   cap=cap, demand=total, allowance=cap.share * total)

    def take(self, used: float, over: float = 0.0) -> None:
        super().take(used, over)
        self.used += used
        self.over += over

    @property
    def reached(self) -> float:
        """Renewable generation over demand of the year's dispatch."""
        return self.used / self.demand if self.demand > 0 else 0.0


def mid_term_ranges(windows: Iterable[tuple[int, int]], factor: int,
                    steps: int) -> list[tuple[int, int]]:
    """The mid-term steps of each dispatch window: for *windows*, each one's
    first step and the one after its last (steps of the dispatch), the first
    and last step (0-based, inclusive) of the mid-term run it reaches, whose
    steps are *factor* steps of the dispatch each and *steps* in all.
    Windows that reach the same mid-term steps are listed once."""
    ranges: list[tuple[int, int]] = []
    for start, end in windows:
        first = min(int(start) // factor, steps - 1)
        last = min(max(-(-int(end) // factor) - 1, first), steps - 1)
        if (first, last) not in ranges:
            ranges.append((first, last))
    return ranges


@dataclass
class MidTermSchedule:
    """What the windows of a year take from its mid-term run, of *steps*
    steps of *step_hours* hours: the reservoir *levels* (unit × bus ×
    (steps + 1), MWh-eq: at the start of each step, then at the end of the
    year; None without a reservoir), per system with a growth cap, the
    renewable energy of each step (*re_energy*, MWh; None without a cap)
    and the operating spending of each step (*spend*, $; None when the run
    does not hold the year's operating budget)."""
    step_hours: int
    steps: int
    levels: Optional[np.ndarray] = None
    re_energy: Optional[list] = None
    spend: Optional[np.ndarray] = None


def _concat_window_series(windows) -> dict:
    """Join per-window ``{key: series}`` dicts along time.

    ``windows`` is a list of ``(dict, keep_steps)``: each series is cut to
    the window's committed steps (the overlap tail belongs to the next
    window), and a key missing from a window (no variable or no binding
    dual there) is zero-filled so every series stays aligned with the
    year's time axis. A window that failed to solve has ``None`` for its
    dict: its steps are NaN in every series.
    """
    keys: list = []
    for d, _ in windows:
        keys.extend(k for k in (d or {}) if k not in keys)
    return {
        k: np.concatenate([
            np.full(n, np.nan) if d is None
            else np.asarray(d[k], dtype=float)[:n] if k in d else np.zeros(n)
            for d, n in windows
        ])
        for k in keys
    }


def _with_failed_windows(parts: list, windows: list) -> list:
    """Per-window arrays of a year, with a NaN block for each window that
    failed to solve, so their concatenation keeps the year's time axis.

    ``parts`` holds the committed steps (last axis) of each solved window, in
    order; ``windows`` is ``(keep_steps, solved)`` for every window of the
    year. A series that is not in every solved window cannot be placed in
    time and is returned as is.
    """
    solved = sum(1 for _, ok in windows if ok)
    if not parts or solved == len(windows) or len(parts) != solved:
        return parts
    lead = np.asarray(parts[0]).shape[:-1]
    it = iter(parts)
    return [next(it) if ok else np.full(lead + (keep,), np.nan) for keep, ok in windows]


def _state_after_failed_window(state: dict, start: int, steps: int,
                               period_steps: int) -> dict:
    """The state the next window starts from after one that did not solve.

    *state* is the one the failed window was given, at step *start* of the
    year; the next window starts *steps* later. The stocks (batteries,
    reservoirs, tanks) stay at their last known level, the best estimate
    there is. What describes the step just before the window (outputs and
    battery flows for the ramps, commitment) is dropped: it is unknown now.
    The fuel in transit keeps its arrival dates, and what was due in the
    failed steps enters in the first one. The quota left of a supply period
    (*period_steps* long) goes when that period is over.
    """
    out = {k: v for k, v in state.items() if k not in (
        "gen_status_before", "gen_output_prev",
        "battery_charge_prev", "battery_discharge_prev")}
    if start // period_steps != (start + steps) // period_steps:
        out.pop("pe_period_quota", None)
    if out.get("pe_in_transit"):
        moved = {}
        for fuel, arrivals in out["pe_in_transit"].items():
            arrivals = np.asarray(arrivals, dtype=float)
            later = arrivals[:, steps:].copy()
            if not later.shape[1]:
                later = np.zeros((arrivals.shape[0], 1))
            later[:, 0] += arrivals[:, :steps].sum(axis=1)
            moved[fuel] = later
        out["pe_in_transit"] = moved
    return out


def _commitment_steps(units: dict, resolution_hours: int) -> int:
    """Steps before a window its commitment depends on: the longest minimum
    up or down time of *units* (configs or their dicts) in steps, at least
    the last one."""
    def longest(unit, name):
        values = unit.get(name) if isinstance(unit, dict) else getattr(unit, name, None)
        return max(np.atleast_1d(values), default=0) if values is not None else 0

    hours = max((longest(u, name) for u in units.values() for name in ("min_up", "min_down")),
                default=0)
    return max(1, math.ceil(hours / resolution_hours))


def _status_before_next_window(before: Optional[np.ndarray], status: np.ndarray,
                               steps: int) -> np.ndarray:
    """Units online (unit × bus × step) in the last *steps* steps before the
    next window: *status*, the steps this window keeps, after *before*, those
    this window was given (none: the units were off). A minimum time longer
    than a window needs the steps of several."""
    if before is None:
        before = np.zeros((*status.shape[:2], 1))
    return np.rint(np.concatenate([before, status], axis=2)[..., -steps:]).astype(np.int16)


def _stamp_power_in_service(ds, in_service: list, i: int) -> None:
    """Record on results dataset ``ds`` the MW in service per node of unit
    ``i`` (``in_service[i]``, see ``Orchestrator._rebuild_unit_names``): the
    readers charge fixed O&M on it and count it as installed capacity (a
    unit the master built has no config in the results file)."""
    if i < len(in_service) and in_service[i] is not None:
        ds.attrs["rated_power"] = np.asarray(in_service[i], dtype=float)


def _stamp_num_units(ds, num_units: list, i: int) -> None:
    """Record on a ``gen_status`` / ``gen_startup`` dataset the units per
    node of generator ``i`` (``num_units[i]``, see
    ``Orchestrator._rebuild_unit_names``): the readers show the units online
    against it and charge each unit start ``start_up_cost / num_units``."""
    if i < len(num_units) and num_units[i] is not None:
        ds.attrs["num_units"] = np.asarray(num_units[i], dtype=np.int64)


def existing_power_in_service(unit: dict, power_key: str, num_nodes: int,
                              year_offset: int, degrade: bool = True) -> list[float]:
    """Per-node MW in service of an existing unit in the dispatch's year, as
    the dispatch charges its fixed O&M (``fixed_om_annual_cost`` in
    power_system.jl): ``unit[power_key]``, nothing at a node where the unit
    has not entered service or is past its ``life_time`` (age =
    ``initial_age`` + *year_offset*, negative before it enters) and, with
    *degrade* (generators), shrunk by ``(1 - degradation_rate)^age``.

    *unit* is the dispatch's config of the unit: after a master run it holds
    the master's capacity (retirements and life extension applied) with no
    degradation and no end of life, so it is taken as is.
    """
    power = _per_node_list(unit.get(power_key) or [], num_nodes)
    age0 = _per_node_list(unit.get("initial_age") or [], num_nodes, 0)
    life = _per_node_list(unit.get("life_time") or [], num_nodes, float("inf"))
    deg = _per_node_list(unit.get("degradation_rate") or [], num_nodes, 0.0)
    out = []
    for p, a0, lt, d in zip(power, age0, life, deg):
        p, age = float(p), float(a0) + year_offset
        if p > 0 and not 0 <= age < float(lt):
            p = 0.0
        elif p > 0 and degrade and float(d) > 0:
            p *= (1.0 - float(d)) ** age
        out.append(p)
    return out


# Operating-cost fields of the candidate technologies written to the results
# file (system_configuration/technologies, /battery_technologies)
_TECH_COST_ATTRS = ("fuel_cost", "fixed_cost", "maintenance_cost", "start_up_cost")
_BAT_TECH_COST_ATTRS = ("maintenance_cost", "fixed_cost")


def unique_unit_names(names: list[str]) -> list[str]:
    """Index-aligned unit names with homonyms made unique.

    The first unit keeps its name; later ones with the same name get
    `` (1)``, `` (2)``… (skipping a candidate that is already taken). This
    is the one convention of the results file: the runner's name lists,
    the HDF5 dataset names and the readers that strip the suffix to find a
    unit's configuration (``financial_analysis``, the results charts).
    """
    used = set()
    out: list[str] = []
    for name in names:
        name = str(name)
        cand, k = name, 0
        while cand in used:
            k += 1
            cand = f"{name} ({k})"
        used.add(cand)
        out.append(cand)
    return out


def _profile_year_block(profile: np.ndarray, year_idx: int, steps: int) -> np.ndarray:
    """Rows of ``profile`` for year ``year_idx`` of the horizon.

    Same rule as the dispatch (``absolute_start_hour``): step ``t`` of year
    ``k`` is row ``k × steps_per_year + t``, wrapping around a shorter
    profile, so a multi-year profile gives each year its own block and a
    one-year profile repeats.
    """
    n = len(profile)
    if n == 0 or steps <= 0:
        return profile[:0]
    rows = (year_idx * steps + np.arange(steps)) % n
    return columnwise(profile, lambda p: np.take(p, rows, axis=0))


def _pe_period_bounds(n_steps: int, period_steps: int) -> list[tuple[int, int]]:
    """``[start, end)`` steps of each primary-energy period of ``n_steps``
    steps from the start of the year: periods of ``period_steps`` steps, the
    last one possibly shorter.
    """
    length = min(period_steps, n_steps) if period_steps > 0 else n_steps
    length = max(length, 1)
    return [(s, min(s + length, n_steps)) for s in range(0, n_steps, length)]


def _merge_pe_windows(windows, period_steps: int) -> dict:
    """Join the primary-energy results of the rolling-horizon windows.

    ``windows`` is a list of ``(pe_result, window_steps, keep_steps)``.
    The per-period quantities (fuel supply, non-electric demand served, fuel
    shortfall, overflow of arrivals, transport flows ``[route x period]``)
    are taken step by step (``pe_result["step_series"]``), cut to the
    window's committed steps (the overlap tail belongs to the next window),
    joined along time and summed into periods of ``period_steps`` steps from
    the start of the year. A period's quantity may be taken in any of its
    steps, so the committed steps hold what was bought and shipped in them,
    not their share of the period's total.
    Each window's costs already cover only its committed steps
    (``PrimaryEnergyAdapter.get_results(keep_steps=...)``) and are summed.
    ``fuel_for_power`` (``{unit: [node x step]}``) is cut to the committed
    steps and joined like the dispatch arrays. Investments and end-of-year
    tank levels come from the last window.
    A window that failed to solve has ``None`` for its result: its steps are
    NaN in the step series, a period sums the steps that were solved (NaN
    when none was), and it adds no cost.
    """
    def _committed_steps(arr, n_steps, keep):
        arr = np.asarray(arr, dtype=float)
        if arr.shape[-1] != n_steps:
            raise ValueError(
                f"primary-energy step series has {arr.shape[-1]} steps, "
                f"expected {n_steps}")
        return arr[..., :keep]

    def _steps(pe, key):
        return ((pe or {}).get("step_series") or {}).get(key) or {}

    def _to_periods(series):
        total = series.shape[-1]
        sums = []
        for s, e in _pe_period_bounds(total, period_steps):
            seg = series[..., s:e]
            sums.append(np.where(np.isnan(seg).all(axis=-1), np.nan,
                                 np.nansum(seg, axis=-1)))
        return np.stack(sums, axis=-1)

    def _missing(pe, shape):
        # A step series the window lacks: none of it (zeros), or NaN when
        # the window failed to solve
        return np.full(shape, np.nan) if pe is None else np.zeros(shape)

    merged: dict = {}
    for key in ("total_fuel_supply", "total_ne_demand_satisfied",
                "total_loss_of_supply", "total_arrival_overflow", "transport_flows"):
        fuels: list = []
        for pe, _, _ in windows:
            fuels.extend(f for f in _steps(pe, key) if f not in fuels)
        merged[key] = {}
        for fuel in fuels:
            parts = []
            shape = next(np.asarray(_steps(pe, key)[fuel]).shape[:-1] for pe, _, _ in windows
                         if fuel in _steps(pe, key))
            for pe, n_steps, keep in windows:
                arr = _steps(pe, key).get(fuel)
                parts.append(_committed_steps(arr, n_steps, keep) if arr is not None
                             else _missing(pe, shape + (keep,)))
            merged[key][fuel] = _to_periods(np.concatenate(parts, axis=-1))
    solved = [w for w in windows if w[0] is not None]
    last_pe = solved[-1][0] if solved else {}
    merged["final_storage_levels"] = last_pe.get("final_storage_levels", {})
    merged["transport_investments"] = last_pe.get("transport_investments", {})
    merged["storage_investments"] = last_pe.get("storage_investments", {})
    for cost_key in ("total_fuel_cost", "total_transport_cost", "total_loss_penalty"):
        merged[cost_key] = sum(float(pe.get(cost_key, 0.0)) for pe, _, _ in solved)
    units: list = []
    for pe, _, _ in solved:
        units.extend(u for u in (pe.get("fuel_for_power") or {}) if u not in units)
    if units:
        merged["fuel_for_power"] = {}
        for unit in units:
            n_nodes = next(np.asarray(pe["fuel_for_power"][unit]).shape[0] for pe, _, _ in solved
                           if unit in (pe.get("fuel_for_power") or {}))
            merged["fuel_for_power"][unit] = np.concatenate([
                np.asarray(pe["fuel_for_power"][unit], dtype=float)[:, :keep]
                if unit in ((pe or {}).get("fuel_for_power") or {})
                else _missing(pe, (n_nodes, keep))
                for pe, _, keep in windows], axis=-1)
    return merged


def gini_coefficient(values, weights=None) -> float:
    """Gini coefficient of ``values`` shared among units of ``weights``
    (equal weights when None), from its Lorenz curve: the units sorted by
    value per weight, the cumulative share of the weights against the
    cumulative share of the values, and the Gini ``1 - Σ_k (X_k - X_{k-1})
    (Y_k + Y_{k-1})``. 0 when every unit holds the same value per weight,
    1 when one unit without weight holds it all. Sasse and Trutnevyte
    (2019) measure the regional equity of near-optimal alternatives so,
    weighting each region by its demand. NaN when the values add up to
    nothing."""
    x = np.clip(np.asarray(values, dtype=float), 0.0, None)
    w = np.ones_like(x) if weights is None else np.clip(
        np.asarray(weights, dtype=float), 0.0, None)
    if x.sum() <= 0 or w.sum() <= 0:
        return float("nan")
    with np.errstate(divide="ignore", invalid="ignore"):
        per_weight = np.where(w > 0, x / np.where(w > 0, w, 1.0), np.inf)
    order = np.argsort(per_weight, kind="stable")
    cum_w = np.concatenate([[0.0], np.cumsum(w[order]) / w.sum()])
    cum_x = np.concatenate([[0.0], np.cumsum(x[order]) / x.sum()])
    return float(1.0 - np.sum(np.diff(cum_w) * (cum_x[1:] + cum_x[:-1])))


class RunAbortedError(RuntimeError):
    """A run stopped before it produced its results (e.g. the master problem
    found no plan): ``esfex run`` reports it and exits with a non-zero code."""


@dataclass
class MasterDayPlan:
    """The days every master of a run models, chosen once
    (``Orchestrator._master_day_plan``)."""

    # Representative days (first steps, 0-based, within a year); None with TSAM
    rep_day_offsets: Optional[list[int]]
    # Critical days (lowest renewable supply against demand), the most
    # critical first
    critical_day_offsets: list[int]
    # Days of the year each representative day and then each critical day
    # stands for; empty = equal shares of the representative days (or TSAM)
    rep_day_weights: list[float]
    # Hours a battery must sustain to count as firm in the adequacy constraint
    storage_firm_hours: float
    # TSAM periods with the critical days appended; None without TSAM
    tsam: Any = None


def _day_plan_digest(plan: MasterDayPlan) -> dict:
    """The days a :class:`MasterDayPlan` models, as plain data: a resumed
    myopic run checks that it plans on the interrupted run's days."""
    tsam = plan.tsam
    return {
        "rep_day_offsets": None if plan.rep_day_offsets is None else [int(d) for d in plan.rep_day_offsets],
        "critical_day_offsets": [int(d) for d in plan.critical_day_offsets],
        "rep_day_weights": [float(w) for w in plan.rep_day_weights],
        "storage_firm_hours": float(plan.storage_firm_hours),
        "tsam_period_start_hours": (None if tsam is None else
                                    [int(h) for h in tsam.period_start_hours]),
        "tsam_period_weights": (None if tsam is None else
                                [float(w) for w in tsam.period_weights]),
    }


@dataclass
class SimulationState:
    """Tracks state across simulation years."""

    year: int
    base_year: int
    units_config: dict[str, Any]
    boundary_conditions: dict[str, Any] = field(default_factory=dict)
    cumulative_investments: dict[str, Any] = field(default_factory=dict)
    cumulative_retirements: dict[str, Any] = field(default_factory=dict)
    # Fuel storage/transport capacity the master built that the current
    # year's dispatch sees: {kind: {fuel: {node or route index: capacity}}}
    primary_energy_capacities: dict[str, Any] = field(default_factory=lambda: {"storage": {}, "transport": {}})


@dataclass
class YearResults:
    """Results from a single year's optimization."""

    year: int
    objective: float
    solve_time: float
    feasible: bool
    # Generation [gen x node x hour]
    gen_output: Optional[np.ndarray] = None
    gen_status: Optional[np.ndarray] = None
    gen_startup: Optional[np.ndarray] = None
    # Curtailment [gen x node x hour]
    curtailment: Optional[np.ndarray] = None
    # Storage [bat x node x hour]
    bat_charge: Optional[np.ndarray] = None
    bat_discharge: Optional[np.ndarray] = None
    bat_soc: Optional[np.ndarray] = None
    # Reserves [node x hour]
    reserve_static: Optional[np.ndarray] = None
    reserve_dynamic: Optional[np.ndarray] = None
    loss_of_reserve_static: Optional[np.ndarray] = None
    loss_of_reserve_dynamic: Optional[np.ndarray] = None
    # Load shedding [node x hour]
    load_shed_array: Optional[np.ndarray] = None
    # CO2 emissions [node x hour]
    co2_emissions: Optional[np.ndarray] = None
    # Network
    power_flow: Optional[dict] = None              # {(from,to): array[hour]}
    # Line losses [node x hour] (MW): half of each line's loss at each end
    line_losses: Optional[np.ndarray] = None
    voltage_angle: Optional[np.ndarray] = None     # [node x hour]
    # AC-specific outputs — populated only when power_flow_mode is acopf_*.
    voltage_magnitude: Optional[np.ndarray] = None        # [bus x hour] in p.u.
    reactive_generation: Optional[np.ndarray] = None      # [gen x bus x hour] in MVAr
    # AC power flow verification of the DC dispatch (esfex.io.ac_verification)
    ac_power_flow: Optional[dict] = None
    # Prices [node x hour]
    prices: Optional[np.ndarray] = None
    # Demand [hour x node]
    demand: Optional[np.ndarray] = None
    # Investment/retirement decisions
    investments: dict[str, float] = field(default_factory=dict)
    retirements: dict[str, float] = field(default_factory=dict)
    # Battery spillage [bat x node x hour]
    bat_spillage: Optional[np.ndarray] = None
    # EV variables [node x hour]
    ev_charging: Optional[np.ndarray] = None
    ev_v2g: Optional[np.ndarray] = None
    ev_soc: Optional[np.ndarray] = None
    ev_loss: Optional[np.ndarray] = None
    # Rooftop solar generation [hour x node] — behind-the-meter, already
    # netted out of demand. Exported as diagnostic only.
    rooftop_generation: Optional[np.ndarray] = None
    # System-wide [hour]
    loss_of_inertia: Optional[np.ndarray] = None
    # Reservoir hydroelectric [gen x node x hour]
    reservoir_level: Optional[np.ndarray] = None
    reservoir_spillage: Optional[np.ndarray] = None
    reservoir_pump: Optional[np.ndarray] = None
    # Electrolyzers [electrolyzer x node x hour], in config order
    electrolyzer_power: Optional[np.ndarray] = None       # MW drawn
    electrolyzer_h2: Optional[np.ndarray] = None          # kg/h of hydrogen
    # Derived metrics (computed post-optimization)
    capacity_factor: Optional[np.ndarray] = None          # [gen x node x hour]
    operating_cost: Optional[np.ndarray] = None           # [gen x node x hour] $/MWh
    lcoe: Optional[np.ndarray] = None                     # [gen x node], the year's
    bat_capacity_factor: Optional[np.ndarray] = None      # [bat x node x hour]
    bat_lcoe: Optional[np.ndarray] = None                 # [bat x node], the year's
    fuel_for_power: Optional[dict] = None                 # {unit: [node x hour]} fuel units/step
    technology_selling_prices: Optional[dict] = None      # {tech_name: {prices_weights, ...}}
    price_energy_component: Optional[np.ndarray] = None   # [hour]
    price_congestion_component: Optional[np.ndarray] = None  # [node x hour]
    # Primary energy results
    primary_energy: Optional[dict] = None                 # {metric: {fuel: array}}
    # N-1 security results
    n1_gen_reserve_duals: Optional[np.ndarray] = None      # [hour] — dual of gen N-1 constraint
    n1_trans_reserve_duals: Optional[dict] = None           # {(i,j): array[hour]} — dual of trans N-1
    n1_binding_contingencies: Optional[list] = None         # List of binding contingency IDs per hour
    n1_security_cost: float = 0.0                           # Incremental cost of N-1 security ($)
    # System-level scalars
    emissions: float = 0.0
    re_penetration: float = 0.0   # RE share: renewable over total generation, energy-weighted
    load_shed: float = 0.0
    total_generation: float = 0.0
    total_demand: float = 0.0
    transmission_losses: float = 0.0  # MWh lost on the lines (DC loss model)
    # Operational RE target: the master trajectory capped at what the plan
    # can deliver; with a target per system (a merged run), their mean
    # weighted by each system's demand
    master_re_target: float = 0.0
    # A merged run's target of each system, {system: share}; None with one
    master_re_target_by_system: Optional[dict] = None
    # The year's operating budget of the dispatch ($):
    # max_annual_operating_cost, or what the plan's investment left of the
    # annual budget (budget_scope: total); None without one
    operating_budget: Optional[float] = None
    # RE growth cap of the dispatch (max_annual_increment), {system: {"cap":
    # renewable generation over demand the year may reach, "anchor": that
    # of the year before, "share": what the dispatch reached, "over": MWh
    # above the cap}}; None without a cap
    re_growth_cap: Optional[dict] = None
    # Line losses against those of the flows (sum_line_losses): of the master
    # solve that planned this year, and of the year's dispatch windows
    master_line_losses: Optional[dict] = None
    dispatch_line_losses: Optional[dict] = None
    # Granular cost decomposition (accumulated from operational windows)
    cost_breakdown: Optional[dict] = None
    # Dispatch windows that failed to solve (1-based): their steps are NaN
    # in the hourly results and the totals above cover the other steps
    failed_windows: list[int] = field(default_factory=list)
    # Steps of the year with a dispatch, and steps in the year
    dispatched_steps: int = 0
    year_steps: int = 0
    # Per step of the year, whether its window solved; None when all did
    dispatched_mask: Optional[np.ndarray] = None
    # The results file the year is written to, and whether the hourly
    # results above were dropped once it was (run() without keep_arrays)
    results_file: Optional[str] = None
    arrays_released: bool = False

    def release_arrays(self) -> None:
        """Drop the year's hourly results, which ``results_file`` holds.
        The scalars stay, and of the other fields the decisions and totals
        of ``YEAR_TOTALS``; a released field reads ``None``, as one the run
        never had."""
        for f in fields(self):
            value = getattr(self, f.name)
            if f.name in YEAR_TOTALS or value is None \
                    or isinstance(value, (bool, int, float, str, np.generic)):
                continue
            setattr(self, f.name, None)
        self.arrays_released = True


# Fields of ``YearResults`` that are not scalars and stay when a year's
# hourly results are released: the master's decisions for the year, its
# cost terms, how its line losses fit the flows, each system's RE target and the
# dispatch windows that failed
YEAR_TOTALS = frozenset({"investments", "retirements", "cost_breakdown",
                         "master_line_losses", "dispatch_line_losses",
                         "master_re_target_by_system", "failed_windows",
                         "re_growth_cap"})



def re_target_positions(target: float, by_year: Optional[dict[int, float]],
                        years: list[int]) -> dict[int, float]:
    """The renewable shares a system's configuration asks for, by the
    position of their year in the plan (1 = the first of *years*): those of
    ``target_re_penetration_by_year`` or, without any,
    ``target_re_penetration`` in the last year. A year before the plan is
    left out. One after it keeps its position, past the plan's length: a
    myopic path heads for it, and no year of the plan is asked for it."""
    if by_year:
        return {int(year) - years[0] + 1: float(share)
                for year, share in sorted(by_year.items()) if int(year) >= years[0]}
    return {len(years): float(target)} if target > 0 else {}


def _re_floor(initial: float, min_inc: float, y: int, highest: float) -> float:
    """The share the minimum increment asks of year *y* (1-based), RE-3a
    (the Julia ``re_increment_floor``): *min_inc* a year from *initial*, up
    to the *highest* target of the system or, without one (0), to 100 %; 0
    without a minimum increment."""
    if min_inc <= 0:
        return 0.0
    return min(min(max(initial, 0.0), 1.0) + y * min_inc, highest if highest > 0 else 1.0)


def re_declared_targets(initial: float, targets: dict[int, float], num_years: int,
                        min_inc: float, max_inc: float) -> list[float]:
    """Yearly RE targets of a perfect-foresight plan (RE-1): each share of
    *targets* (``re_target_positions``) in its own year and nothing in the
    others, whose shares the plan chooses knowing the targets ahead. A
    target is never above what *max_inc* a year from *initial* reaches, and
    with a minimum increment every year asks at least its floor (RE-3a),
    which stops at the highest target. The Julia ``calculate_target_ratios``
    gives the same for a target in the
    last year."""
    highest = max(targets.values(), default=0.0)
    return [max(_re_floor(initial, min_inc, y, highest),
                min(targets.get(y, 0.0), initial + y * max_inc, 1.0))
            for y in range(1, num_years + 1)]


def re_target_trajectory(initial: float, targets: dict[int, float], num_years: int,
                         min_inc: float, max_inc: float) -> list[float]:
    """Yearly RE targets of a myopic plan (RE-1m), whose one-year masters do
    not see the targets ahead: straight lines from *initial*, the share
    before the first year's builds (year 0, as RE-3's floor and growth cap
    count it), through each share of *targets* (``re_target_positions``) in
    its year, each yearly step clamped to ``[min_inc, max_inc]``, never
    above the highest target. After the last target only the floor of a
    minimum increment is left (RE-3a), or nothing."""
    path: list[float] = []
    highest = max(targets.values(), default=0.0)
    prev = initial          # the target of the year before
    start, share = 0, initial   # where the present line starts
    for y in range(1, num_years + 1):
        ahead = min((k for k in targets if k >= y), default=None)
        if ahead is None:
            path.append(_re_floor(initial, min_inc, y, highest))
            continue
        tau = share + (y - start) / (ahead - start) * (targets[ahead] - share)
        prev = min(prev + min(max(tau - prev, min_inc), max(max_inc, min_inc)), highest)
        path.append(prev)
        if y == ahead:
            start, share = y, targets[y]
    return path


# $/MWh missing from an RE target when ``penalties.fre_penetration_loss`` is
# not positive (Julia: DEFAULT_RE_SHORTFALL_PENALTY)
DEFAULT_RE_SHORTFALL_PRICE = 100.0


def zero_demand(hours: int, num_nodes: int) -> np.ndarray:
    """``[hours × num_nodes]`` of zeros held as one value (read-only): the
    EV demand of a system without EVs."""
    return np.broadcast_to(0.0, (hours, num_nodes))


def demand_with_nodes(demand: np.ndarray, extra: int) -> np.ndarray:
    """*demand* ``[hours × nodes]`` with *extra* more nodes that have none
    (development-zone nodes). A demand of zero everywhere stays one value."""
    if not demand.any():
        return zero_demand(demand.shape[0], demand.shape[1] + extra)
    return np.hstack([demand, np.zeros((demand.shape[0], extra))])


def _demand_weighted_mean(values: list[float], node_sets: list[list[int]],
                          demand: np.ndarray) -> float:
    """Mean of ``values`` (one per system) weighted by each system's demand
    (the columns ``node_sets`` of ``demand``, hours × nodes); the plain mean
    without demand."""
    weights = [float(demand[:, nodes].sum()) for nodes in node_sets]
    total = sum(weights)
    if total <= 0:
        return float(np.mean(values)) if values else 0.0
    return sum(v * w for v, w in zip(values, weights)) / total


def dispatch_re_targets(years_range: list[int],
                        re_paths: list[list[float]]) -> dict[int, Any]:
    """Each year's RE target for the dispatch: the target its master had
    (``re_declared_targets``, or ``re_target_trajectory`` in a myopic run;
    0 in a year without a target). With one path, its value; with a path
    per system (a merged multi-system run), the list of the systems' values
    in their order: the dispatch has a target row per system, like the
    master. Never the share the master's plan reached on its own days: that
    is an outcome of the plan, not a target, and is there with or without a
    target."""
    if len(re_paths) == 1:
        return {year: re_paths[0][y_idx] for y_idx, year in enumerate(years_range)}
    return {year: [path[y_idx] for path in re_paths]
            for y_idx, year in enumerate(years_range)}


def re_share(renewable_generation: float, total_generation: float) -> float:
    """The RE share: renewable over total generation (0 without
    generation), energy-weighted over whatever the two sums cover (a window,
    a year, several years). Renewable means a unit of type "Renewable"
    (Julia ``is_renewable_unit``); battery discharge is neither. 100 % means
    no fossil generation."""
    total = float(total_generation)
    return float(renewable_generation) / total if total > 0 else 0.0


# Line losses this share above those of the flows are logged at INFO
_LINE_LOSS_EXCESS_INFO = 0.01


def sum_line_losses(models: list[dict]) -> Optional[dict]:
    """How the line losses of solved models (``adapters.line_loss_totals``:
    a year's dispatch windows, or one master) fit their flows: ``excess``,
    the share by which the lines lose more than the loss model's curve gives
    for their flows (whole windows, look-ahead included), ``solves`` and
    ``windows``, the models summed. ``None`` without any."""
    if not models:
        return None
    lost, of_flows = (sum(m[key] for m in models) for key in ("lost", "of_flows"))
    return {"excess": lost / of_flows - 1.0 if of_flows > 0 else 0.0,
            "solves": sum(m["solves"] for m in models), "windows": len(models)}


def log_line_losses(what: str, fit: Optional[dict]) -> None:
    """Log :func:`sum_line_losses` of *what*, at INFO when its lines lose more
    than their flows do (``loss_model`` ``pwl`` or ``linear``)."""
    if not fit:
        return
    level = logging.INFO if fit["excess"] > _LINE_LOSS_EXCESS_INFO else logging.DEBUG
    logger.log(level, f"{what} line losses: {fit['excess']:+.2%} against those of the "
                      f"flows ({fit['solves']} solves of {fit['windows']} models)")


# Economic lifetime of a build without a positive one (the Julia
# DEFAULT_ASSET_LIFETIME)


def earlier_build_annuities(streams: Iterable[tuple], y_idx: int) -> float:
    """Investment annuities ($) myopic year *y_idx* (0-based) pays on the
    capacity earlier myopic years built. *streams* holds ``(build year
    index, life, annuity per year)`` with 0-based build years; a build pays
    from its build year while its age is below its life, as the Julia
    ``annuity_years`` (``DEFAULT_ASSET_LIFETIME`` when not positive). A
    one-year master charges only the annuities of what that year builds, so
    these are what its objective leaves out next to a perfect-foresight
    year."""
    total = 0.0
    for build, life, annuity in streams:
        if build < y_idx and within_life(build, life, y_idx):
            total += annuity
    return total


def _warn_flat_renewable(kind: str, key: str) -> None:
    """Log that a renewable unit without an availability profile is modelled
    as available in every hour (capacity factor 1.0)."""
    logger.warning(
        "%s %r is Renewable but has no availability_file: it is modelled as "
        "available at full capacity in every hour (capacity factor 1.0). "
        "Right for dispatchable renewables (biomass, geothermal); set a "
        "profile for solar, wind and other variable sources.", kind, key)


def technology_unit_fields(tech, rep, rep_curve=None) -> dict:
    """Operating parameters of a generator built from candidate technology *tech*.

    Shared by the dispatch's virtual generators (master investments, per
    bus) and the myopic master's units built in earlier years (per node).
    ``rep(arr, default)`` lays a per-node technology list out on the unit's
    array positions; ``rep_curve(curves)`` does the same for the bidding
    curves (default: the technology's own list). Capacity, age, lifetime,
    degradation and investment fields are left to the caller.
    """
    return {
        "name": f"Investment {tech.name}",
        "type": tech.type,
        "fuel": tech.fuel,
        # A fraction of the rated power, like every generator's min_power
        "min_power": rep(tech.min_output, 0.0),
        "eff_at_rated": rep(tech.eff_at_rated, 0.0),
        "eff_at_min": rep(tech.eff_at_min, 0.0),
        "ramp_up": rep(tech.ramp_up, 0.0),
        "ramp_down": rep(tech.ramp_down, 0.0),
        "min_up": rep(tech.min_up, 0),
        "min_down": rep(tech.min_down, 0),
        "fuel_cost": rep(tech.fuel_cost, 0.0),
        "fuel_cost_curve": (rep_curve(tech.fuel_cost_curve) if rep_curve
                            else (list(tech.fuel_cost_curve) if tech.fuel_cost_curve else None)),
        "fixed_cost": rep(tech.fixed_cost, 0.0),
        "maintenance_cost": rep(tech.maintenance_cost, 0.0),
        "start_up_cost": rep(tech.start_up_cost, 0.0),
        "inertia": rep(tech.inertia, 0.0),
        "droop": rep(tech.droop, 0.05),
        "governor_time_const": rep(tech.governor_time_const, 5.0),
        "risk_coefficient": rep(tech.risk_coefficient, 1.0),
        "availability_file": tech.availability_file,
        "frequency_hz": tech.frequency_hz,
        "current_type": tech.current_type,
        "reservable": tech.reservable,
    }


# Master builds (MW, MWh) at or below this are solver noise, not builds: the
# master's CAPACITY_TOL (master_problem.jl), which already reports them as 0.
# An interior-point solve without crossover leaves values like 1e-6 MW on
# capacity it did not build; carried into a later myopic year or the dispatch
# they made rows like `gen <= 2e-9` (round 36). Anything larger is kept in
# full: the master paid for it, so the dispatch and the later years' fleet
# see the same capacity (a battery's power and energy always together).
MIN_BUILD = 1e-3


def remaining_limit(limit: float, used: float) -> float:
    """Room left under an investment limit after *used* was built: 0 when
    at most :data:`MIN_BUILD` is left (a master that built up to the limit
    leaves e.g. 3e-7 MW, which the next myopic year must not see as room)."""
    left = float(limit) - float(used)
    return left if left > MIN_BUILD else 0.0


def budget_left(budget: Optional[float], spent: float) -> float:
    """What a planned year left of the annual *budget* ($) for what later
    myopic years pay in it (construction with a ``lead_time``): 0 when at
    most a millionth is left, the solver's tolerance on a budget spent in
    full. ``inf`` without a budget."""
    if budget is None:
        return float("inf")
    left = float(budget) - spent
    return left if left > 1e-6 * float(budget) else 0.0


_MASTER_BUILD_CATEGORIES = (
    'tech_investment', 'bat_tech_power_investment', 'bat_tech_capacity_investment',
    'transfer_investment', 'converter_investment', 'reservoir_investment')


def master_year_builds(year_data: dict) -> dict[str, float]:
    """One year's master investments ``{key: MW or MWh}`` from the solution's
    per-year categories, every build above :data:`MIN_BUILD`."""
    return {key: float(value)
            for category in _MASTER_BUILD_CATEGORIES
            for key, value in (year_data.get(category) or {}).items()
            if value > MIN_BUILD}


def corridor_builds(investments: dict[str, float]) -> dict[tuple[int, int], float]:
    """MW per transmission corridor ``(i, j)``, ``i < j`` (0-based master
    buses), of one year's ``transfer_investment_{i}_{j}`` keys. The master
    holds one value per corridor, keyed ``i < j``; a corridor given in both
    orders (results of an earlier version) takes the larger of the two."""
    corridors: dict[tuple[int, int], float] = {}
    for key, value in investments.items():
        if not key.startswith("transfer_investment_"):
            continue
        parts = key.split("_")
        if len(parts) < 4:
            continue
        i, j = int(parts[2]), int(parts[3])
        pair = (min(i, j), max(i, j))
        corridors[pair] = max(corridors.get(pair, 0.0), float(value))
    return corridors


@contextmanager
def _growing_interfaces(system):
    """Raise both limits of each transmission interface of *system* by the MW
    its lines and transformers gain inside the block: what the master builds
    on them (Julia ``add_interface_constraints!``)."""
    interfaces = system.transmission_interfaces

    def capacity():
        lines = {ln.line_id: ln.capacity_mw or 0.0 for ln in system.transmission_lines_geo}
        rated = {tr.name: tr.rated_power_mva for tr in system.transformers}
        return [sum(lines[k] for k in i.lines) + sum(rated[k] for k in i.transformers)
                for i in interfaces]

    before = capacity() if interfaces else []
    yield
    for interface, old, new in zip(interfaces, before, capacity() if interfaces else []):
        interface.limit_mw += new - old
        if interface.reverse_limit_mw is not None:
            interface.reverse_limit_mw += new - old


def node_link_interfaces(interfaces, lines, transformers, buses, links) -> list:
    """The interfaces of a bus-level network on *links*, the master's network
    of one line per pair of nodes and current type.

    A link carries the flow of every branch of its pair. The capacity of
    those the interface does not name, and of those it names inside a node,
    is room beyond its limits, so the master allows whatever the dispatch
    can do.
    """
    def pair(br):
        return (*_node_pair(br, buses), getattr(br, "current_type", "AC"))

    def capacity(br):
        return float(getattr(br, "rated_power_mva", None) or getattr(br, "capacity_mw", None) or 0)

    link_of = {(ln.from_node, ln.to_node, ln.current_type): ln.line_id for ln in links}
    of_pair: dict[tuple, float] = {}
    for br in [*lines, *transformers]:
        of_pair[pair(br)] = of_pair.get(pair(br), 0.0) + capacity(br)
    by_id = ({ln.line_id: ln for ln in lines}, {tr.name: tr for tr in transformers})
    out = []
    for interface in interfaces:
        inside = 0.0                             # named, but on no link
        named_mw: dict[tuple, float] = {}
        signs: dict[tuple, int] = {}
        for named, branches in zip((interface.lines, interface.transformers), by_id):
            for name, sign in named.items():
                br = branches[name]
                a, b = _branch_nodes(br, buses)
                if pair(br) not in link_of:
                    inside += capacity(br)
                    continue
                named_mw[pair(br)] = named_mw.get(pair(br), 0.0) + capacity(br)
                sign = sign if a < b else -sign
                if signs.setdefault(pair(br), sign) != sign:
                    raise ValueError(
                        f"transmission interface {interface.name!r}: its branches between "
                        f"nodes {a} and {b} count in opposite directions")
        if signs:
            room = inside + sum(of_pair[key] - mw for key, mw in named_mw.items())
            out.append(interface.model_copy(update=dict(
                lines={link_of[key]: sign for key, sign in signs.items()}, transformers={},
                limit_mw=interface.limit_mw + room, reverse_limit_mw=interface.reverse_mw + room)))
    return out


def _add_build(branches: list, attr: str, mw: float) -> None:
    """Add *mw* to *attr* (``capacity_mw`` of lines, ``rated_power_mva`` of
    transformers) of *branches*, in proportion to its value, equally when
    it is 0 on all of them: the master's split of a corridor's build
    (``corridor_build_shares``)."""
    total = sum(float(getattr(br, attr, 0.0) or 0.0) for br in branches)
    for br in branches:
        value = float(getattr(br, attr, 0.0) or 0.0)
        setattr(br, attr, value + (mw * value / total if total > 0 else mw / len(branches)))


def transformers_by_pair(system, by_node: bool = False) -> dict[tuple[int, int], list]:
    """Transformers of *system* per pair of buses ``(i, j)``, ``i < j``, with
    the ends the models give them (``transformer_bus_pairs``); per pair of
    nodes with *by_node*. One with both ends on the same bus (or node) joins
    nothing and is left out."""
    transformers = getattr(system, "transformers", None) or []
    if not transformers:
        return {}
    buses = getattr(system, "buses", None) or []
    ends = transformer_bus_pairs(
        transformers, getattr(system, "transmission_lines_geo", None), buses,
        int(getattr(system, "num_nodes", 0) or 0))

    def place(idx: int) -> int:
        return buses[idx].parent_node if by_node and idx < len(buses) else idx

    pairs: dict[tuple[int, int], list] = {}
    for trafo, (a, b) in zip(transformers, ends):
        a, b = place(a), place(b)
        if a != b:
            pairs.setdefault((min(a, b), max(a, b)), []).append(trafo)
    return pairs


def add_corridor_builds(system, corridors: dict[tuple[int, int], float]) -> None:
    """Add the MW built on each corridor ``(i, j)`` (the master's buses,
    which are *system*'s buses, or its nodes when it has none) to *system*
    as existing capacity: to the node adjacency matrix, and to the lines
    joining the two buses, in proportion to their capacity (equally when
    they have none), as the dispatch receives the master's builds. On a
    pair of buses joined by transformers only, the MW raise their rating
    the same way: the master counts them on the transformers' limit."""
    if not corridors:
        return
    from collections import defaultdict
    buses = system.buses or []
    n = system.num_nodes

    def node(idx: int) -> int:
        return buses[idx].parent_node if idx < len(buses) else idx

    flat = list(system.nodes.nodes_connections or [])
    conn = np.array(flat, dtype=float).reshape(n, n) if len(flat) == n * n else None
    lines: dict[tuple[int, int], list] = defaultdict(list)
    for ln in system.transmission_lines_geo or []:
        fb, tb = ln.from_bus, ln.to_bus
        if fb is not None and tb is not None and fb != tb:
            lines[(min(fb, tb), max(fb, tb))].append(ln)
    transformers = transformers_by_pair(system)
    with _growing_interfaces(system):
        for (i, j), mw in corridors.items():
            ni, nj = node(i), node(j)
            if conn is not None and 0 <= ni < n and 0 <= nj < n and ni != nj:
                conn[ni, nj] += mw
                conn[nj, ni] += mw
            pair = (min(i, j), max(i, j))
            if pair in lines:
                _add_build(lines[pair], "capacity_mw", mw)
            elif pair in transformers:
                _add_build(transformers[pair], "rated_power_mva", mw)
    if conn is not None:
        system.nodes.nodes_connections = conn.flatten().tolist()


def units_of_capacity(power_mw: float, unit_size_mw: float) -> int:
    """Units of *unit_size_mw* MW that *power_mw* MW of a built technology
    reaches unit commitment as: ``ceil(power / unit_size)`` (no unit larger
    than the declared size), and one unit when the technology has no unit
    size or nothing is built."""
    if unit_size_mw <= 0 or power_mw <= 0:
        return 1
    return max(1, math.ceil(power_mw / unit_size_mw - 1e-6))


def units_in_service(num_units: int, rated_mw: float, power_mw: float,
                     degradation_rate: float = 0.0, age: float = 0.0) -> int:
    """Units of an existing plant of *num_units* units and *rated_mw* MW that
    are left when the master keeps *power_mw* MW of it.

    Degradation shrinks every unit, so a capacity at or above the degraded
    rating ``rated × (1 − degradation)^age`` keeps all units. Less (a partial
    life extension) keeps ``ceil(num_units × power / degraded rating)``
    units: whole units of the original size, the last one possibly smaller.
    """
    n = max(1, int(num_units))
    if n == 1 or rated_mw <= 0:
        return n
    ref = rated_mw * (1.0 - degradation_rate) ** max(age, 0.0)
    if ref <= 0 or power_mw >= ref * (1 - 1e-6):
        return n
    return min(n, max(1, math.ceil(n * power_mw / ref - 1e-6)))


def rated_bat_tech_power(builds, y_idx: int, lifetimes: list[float]) -> dict[int, np.ndarray]:
    """Rated (not degraded) MW of each battery technology in service in
    master year *y_idx*: the sum of its builds of the years ``y ≤ y_idx``
    still within the technology's lifetime (``y_idx − y < lifetime``).

    *builds* maps a build year to ``{technology index (1-based): MW per
    master bus}``, as the master's ``bat_tech_power_investment``;
    *lifetimes* lists the technologies' lifetimes in that order. The
    master's ``cumulative_bat_tech_power`` holds the same builds degraded
    by age; the fixed O&M stays on this rated power (round 12).
    """
    out: dict[int, np.ndarray] = {}
    for y, by_tech in builds.items():
        y = int(y)
        if y > y_idx:
            continue
        for bt, mw in by_tech.items():
            bt = int(bt)
            if not 1 <= bt <= len(lifetimes) or y_idx - y >= lifetimes[bt - 1]:
                continue
            mw = np.asarray(mw, dtype=float)
            out[bt] = out[bt] + mw if bt in out else mw.copy()
    return out


def battery_technology_unit_fields(bat_tech, rep) -> dict:
    """Operating parameters of a battery built from battery technology *bat_tech*.

    Counterpart of :func:`technology_unit_fields` for storage; power,
    energy, age, lifetime and investment fields are left to the caller.
    """
    return {
        "_type": "battery",
        "type": "Storage",
        "name": f"Investment {bat_tech.name}",
        "efficiency_charge": rep(bat_tech.efficiency_charge, 0.95),
        "efficiency_discharge": rep(bat_tech.efficiency_discharge, 0.95),
        "soc_initial": rep(bat_tech.soc_initial, 0.0),
        "max_DoD": rep(bat_tech.max_DoD, 0.0),
        "maintenance_cost": rep(bat_tech.maintenance_cost, 0.0),
        "inertia": rep(bat_tech.inertia, 0.0),
        "throughput_degradation_cost": rep(bat_tech.throughput_degradation_cost, 0.0),
        "risk_coefficient": rep(bat_tech.risk_coefficient, 1.0),
        "ramp_up": rep(bat_tech.ramp_up, 0.0),
        "ramp_down": rep(bat_tech.ramp_down, 0.0),
        "fixed_cost": rep(bat_tech.fixed_cost, 0.0),
        "reservable": bat_tech.reservable,
        "inter_period_linking": bat_tech.inter_period_linking,
        "availability_file": bat_tech.availability_file,
        "spillage": bat_tech.spillage,
        "current_type": bat_tech.current_type,
    }


def _pad_zeros(arr, n: int) -> list:
    """*arr* as a list of at least *n* floats, padded with zeros (a per-node
    quantity a unit does not have at the missing nodes)."""
    out = [float(v) for v in (arr or [])]
    return out + [0.0] * (n - len(out))


# rooftex's initial adoption fraction of a node without one
_ROOFTEX_DEFAULT_INITIAL_ADOPTION = 0.05


def _per_node_list(arr, n: int, default=0.0) -> list:
    """A per-node list of length *n*: a single value is broadcast, a short
    list is padded with its last value."""
    if not arr:
        return [default] * n
    if len(arr) >= n:
        return list(arr[:n])
    if len(arr) == 1:
        return [arr[0]] * n
    return list(arr) + [arr[-1]] * (n - len(arr))


def _node_values_on_buses(arr, num_buses: int, bus_to_node, default=0.0) -> list:
    """A candidate technology's per-node list laid out on the *num_buses*
    buses of a unit built from it: each bus gets its parent node's value
    (``bus_to_node[b]``; *default* past the list). Without a node-to-bus
    mapping the buses are the nodes, in order. A single value is broadcast.

    The list is per node whatever its length: a merged system pads it to
    every system's nodes (zero at the other systems'), and a network can
    have fewer buses than nodes, so a list at least as long as the bus list
    is not per bus. Reading its first *num_buses* entries, or broadcasting
    the first one, gave the buses another node's value (another system's
    padding zero: no maintenance or throughput cost)."""
    if not arr:
        return [default] * num_buses
    if len(arr) == 1:
        return [arr[0]] * num_buses
    if bus_to_node is None:
        return (list(arr[:num_buses]) if len(arr) >= num_buses
                else [arr[0]] * num_buses)
    return [arr[node] if 0 <= node < len(arr) else default
            for node in bus_to_node[:num_buses]]


def _unit_node_span(offsets: dict, unit_key: str, num_nodes: int) -> tuple[str, int, int]:
    """``(system, first node, node count)`` of a merged unit key.

    Merged keys are ``{system}__{key}``: the unit's per-node data are its
    own system's, at that system's offset in the merged node set. A key
    of no listed system (or no *offsets*) spans all nodes.
    """
    names = list(offsets)
    offs = list(offsets.values())
    for i, sname in enumerate(names):
        if str(unit_key).startswith(f"{sname}__"):
            end = offs[i + 1] if i + 1 < len(offs) else num_nodes
            return sname, offs[i], end - offs[i]
    return "", 0, num_nodes


def _system_profile_loader(offsets: dict, num_nodes: int, read, fill: float):
    """``load(key, file) -> [hours x num_nodes]`` for per-node unit profiles.

    A profile file holds one column per node of the unit's own system
    (*read(node count)*); it was read as if it covered the merged
    node set, so a second system's units got the first system's columns.
    Each system's read is placed at its own nodes. Units of different
    systems sharing a file get one array with each system's columns at
    its nodes (a unit has capacity only at its own system's nodes);
    columns no system has read hold *fill*.

    A file with a single column holds wherever the unit stands: it is kept
    as that one column for the merged node set (``uniform_profile``), with
    no copy per node and nothing to place.
    """
    merged: dict[str, np.ndarray] = {}
    placed: set = set()

    def load(unit_key: str, file_key: str) -> np.ndarray:
        sname, off, cnt = _unit_node_span(offsets, unit_key, num_nodes)
        arr = merged.get(file_key)
        if (file_key, sname) not in placed:
            prof = np.asarray(read(cnt), dtype=float)
            if prof.ndim == 1:
                prof = prof[:, None]
            col = uniform_column(prof)
            if col is not None and (arr is None or uniform_column(arr) is not None):
                if arr is None:
                    arr = uniform_profile(col, num_nodes)
            elif arr is None and off == 0 and cnt == num_nodes and prof.shape[1] == cnt:
                arr = prof
            else:
                if arr is None:
                    arr = np.full((prof.shape[0], num_nodes), fill, dtype=float)
                elif uniform_column(arr) is not None:
                    # another system read one column of this file: laid out
                    # to place this system's columns
                    arr = np.array(arr)
                rows = np.arange(arr.shape[0]) % prof.shape[0]
                arr[:, off:off + cnt] = prof[rows, :cnt]
            merged[file_key] = arr
            placed.add((file_key, sname))
        return arr

    return load


def _profiles_with_zone_nodes(cache: dict, num_nodes: int, ref_nodes: list[int]) -> dict:
    """The preloaded profiles ``[hours × num_nodes]`` of *cache* with one
    more column per zone node, in the zones' order: the column of the zone's
    reference node (*ref_nodes*). A profile with one column for every node
    stays one; keys that share a profile still share it. Entries of another
    width are left as they are.

    The columns were appended one zone at a time, each pass skipping the
    profiles the pass before had already widened: with two or more zones a
    profile got one column for the first zone only.
    """
    widened: dict[int, np.ndarray] = {}
    out = {}
    for key, profile in cache.items():
        if getattr(profile, "ndim", 0) == 2 and profile.shape[1] == num_nodes:
            if id(profile) not in widened:
                widened[id(profile)] = with_nodes(
                    profile, num_nodes + len(ref_nodes), lambda p: np.hstack(
                        [p] + [p[:, r:r + 1] for r in ref_nodes]))
            profile = widened[id(profile)]
        out[key] = profile
    return out


class Orchestrator:
    """
    Main orchestrator for ESFEX simulations.

    Coordinates the multi-year capacity expansion and operational
    optimization workflow.
    """

    def __init__(
        self,
        config: ESFEXConfig,
        output_dir: Optional[Union[str, Path]] = None,
        config_path: Optional[Union[str, Path]] = None,
    ):
        """
        Initialize the orchestrator.

        Args:
            config: Validated ESFEXConfig object
            output_dir: Directory for output files
            config_path: Path to the configuration file (for relative path resolution)
        """
        self.config = config
        self.output_dir = Path(output_dir or "./results")
        self.config_path = Path(config_path) if config_path else None
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Setup logging
        self._setup_logging()

        # Merge all selected systems into a single unified SystemConfig.
        # Inter-system links become additional transmission connections.
        self._system_node_offsets: dict[str, int] = {}
        self._system_names: list[str] = list(config.meta_network.systems)
        merged_master, merged_operational, offsets = self._merge_systems(config)
        self._system_node_offsets = offsets
        # Master problem: node-level network (adjacency matrix, no DC-OPF)
        self.master_system = merged_master
        # Operational dispatch: full bus-level network for DC-OPF
        self.primary_system = merged_operational
        self.system_name = "_".join(self._system_names)

        # Initialize state
        self.state: Optional[SimulationState] = None
        self.results: list[YearResults] = []
        # How the line losses of the master solve fit its flows
        # (sum_line_losses), per planned year
        self._master_line_losses: dict[int, dict] = {}
        # The master's operation on the days it models
        # (esfex.io.master_operation), its step (h) and first year
        self._master_operation: dict = {}
        self._master_operation_written: set[int] = set()
        self._master_operation_step = 1
        self._master_first_year = 0
        # Each system's (name, first bus, buses, initial RE share, target,
        # least and most yearly increment) as the master had them; empty with
        # one system
        self._master_re_ranges: list[tuple] = []
        self.master_solution: Optional[dict] = None  # set by run(master_only=True)
        # What the dispatch takes from the plan besides the builds
        # (_record_plan_limits): the capital the plan pays in each year of
        # its budget ($), and each system's renewable generation over
        # demand by year (the year before the first: the initial share)
        self._plan_budget_investment: dict[int, float] = {}
        self._plan_re_share: dict[str, dict[int, float]] = {}
        # Renewable generation over demand the dispatch reached, {year:
        # {system: share}}: the next year's growth cap is measured from it
        self._dispatch_re_share: dict[int, dict[str, float]] = {}
        # Myopic runs: {year: {"objective", "earlier_annuities", "total"}} ($)
        self.myopic_year_costs: dict = {}
        # Binding constraints, duals and paid slacks of each master solve
        # ({"year_{YYYY}" | "all": group}, esfex.io.master_diagnostics)
        self.master_diagnostics: dict[str, dict] = {}

        logger.debug(f"Orchestrator initialized for system: {self.system_name}")
        logger.debug(f"Mode: {config.simulation_mode}")
        logger.debug(f"Solver: {config.solver.name}")

        # What a myopic run's checkpoint identifies the case by (hash of the
        # configuration and its input files), taken before the plugins
        # adjust the configuration, as `esfex run --dry-run --resume` sees it
        self._case_fingerprint: Optional[dict] = None
        if (config.simulation_mode == "development"
                and getattr(config.master_problem, "planning_mode", None) == "myopic"):
            from esfex.io.checkpoint import fingerprint

            try:
                self._case_fingerprint = fingerprint(config, self.config_path)
            except Exception as e:  # never fail a run over its checkpoint
                logger.warning(f"This run writes no checkpoint and cannot be resumed: "
                               f"fingerprinting the case failed ({type(e).__name__}: {e})")

        # Plugin manager (runtime overlays — never modifies core source)
        from esfex.plugins import get_plugin_manager
        self._pm = get_plugin_manager()
        self._pm.load_all(config, gui_mode=False, project_dir=self.config_path.parent if self.config_path else None)
        plugin_errors = self._pm.apply_config(config)
        if plugin_errors:
            raise ValueError(
                "Invalid plugin configuration:\n  " + "\n  ".join(plugin_errors))
        self._pm.register_julia_modules()

        # Progress tracking
        self._progress: Optional[Progress] = None
        self._year_task = None
        self._window_task = None

        # Existing units the NPV-based retirement retired (npv_retirement):
        # dicts with kind, key, name, bus, node, npv ($), iteration, year,
        # index, capacity_mw and share (see _record_npv_retirements)
        self._npv_retirements: list[dict] = []

    def _setup_logging(self):
        """Attach the run's file handler and ensure a console handler exists.

        The console handler is owned by :mod:`esfex.logging_config`
        and is idempotent: if cli.py already installed one we
        re-tune it instead of adding a second (which used to make every
        ``logger.info`` line appear twice).
        """
        log_dir = self.output_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_file = log_dir / f"optimization_{timestamp}.log"

        from esfex.logging_config import (
            setup_console_logging, setup_file_logging,
        )
        setup_file_logging(log_file)
        # Honour the per-yaml console_level. If a CLI front-end already
        # set "debug" via --verbose, our normalisation in setup_console_logging
        # keeps that level only if explicitly requested again; otherwise
        # the run's config wins (which is the natural reading: the file
        # the user just chose to run determines its own verbosity).
        cfg_level = getattr(getattr(self.config, "logging", None), "console_level", "basic")
        setup_console_logging(level=cfg_level)

        logger.debug(f"Logging to: {log_file}")

    # ------------------------------------------------------------------
    # Multi-system merge
    # ------------------------------------------------------------------
    @staticmethod
    def _merge_systems(
        config: ESFEXConfig,
    ) -> Tuple["SystemConfig", "SystemConfig", dict[str, int]]:
        """Merge all systems in *config.meta_network.systems* into one.

        Each system's per-node arrays are padded so that generators /
        batteries / technologies from system *A* have zero entries at
        positions that belong to system *B*, and vice-versa.

        Inter-system links (``config.meta_network.systems_links``) of
        type ``transmission`` are injected into the merged adjacency
        matrix so the optimiser "sees" them as regular transmission lines;
        ``fuel_route`` links become primary-energy transport routes
        (``fuel_transport_routes``) between the two systems' nodes.

        Each system keeps its own CO2 budget and violation penalty over
        its own nodes (``co2_budget_by_system``).

        Returns
        -------
        merged_master : SystemConfig
            Node-level unified system for the master investment problem
            (synthetic node-level ``master_lines`` with from_bus/to_bus).
        merged_operational : SystemConfig
            Bus-level unified system for the operational subproblems
            (full electrical bus network + propagated ``gui_layout``).
        node_offsets : dict[str, int]
            ``{system_name: first_global_node_index}``.
        """
        import math
        from esfex.config.schema import (
            SystemConfig, NodeConfig, TechnologyConfig,
            BatteryTechnologyConfig, GeneratorConfig, BatteryConfig,
            CO2BudgetConfig, MergedSystem, SystemCO2Budget,
        )

        sys_names = list(config.meta_network.systems)
        systems = [config.systems[n] for n in sys_names]

        # Shortcut: single SINGLE-NODE system → no merging needed.
        # A multi-node single system still needs the merge pipeline so it
        # gets synthetic node-level master_lines (with from_bus/to_bus),
        # the bus-level merged_operational network, gui_layout
        # propagation and per-bus rated_power expansion.  Without this a
        # multi-node single-system master has no inter-node transmission
        # and existing generation capacity is not honoured (it sheds
        # everything).  Single-node systems (e.g. island grids) have no
        # inter-node transmission anyway, so the bare shortcut is safe.
        if len(systems) == 1:
            _s0 = systems[0]
            _nn0 = _s0.nodes.num_nodes or int(
                math.sqrt(len(_s0.nodes.nodes_connections))
            )
            if _nn0 <= 1:
                return _s0, _s0, {sys_names[0]: 0}

        # --- 1. Compute node offsets ------------------------------------
        node_counts = []
        for s in systems:
            nn = s.nodes.num_nodes or int(math.sqrt(len(s.nodes.nodes_connections)))
            node_counts.append(nn)
        total_nodes = sum(node_counts)

        offsets: dict[str, int] = {}
        cum = 0
        for name, nc in zip(sys_names, node_counts):
            offsets[name] = cum
            cum += nc

        logger.info(
            f"Merging {len(systems)} systems → {total_nodes} nodes  "
            f"({', '.join(f'{n}:{nc}' for n, nc in zip(sys_names, node_counts))})"
        )

        # --- 2. Merge adjacency matrix (block-diagonal + links) ---------
        merged_adj = [0.0] * (total_nodes * total_nodes)

        for sname, sys, nc in zip(sys_names, systems, node_counts):
            off = offsets[sname]
            src = sys.nodes.nodes_connections
            for i in range(nc):
                for j in range(nc):
                    merged_adj[(off + i) * total_nodes + (off + j)] = src[i * nc + j]

        # Electrical inter-system links. Fuel-route links carry fuel, not
        # power: they become primary-energy routes further down.
        electrical_links = [lk for lk in config.meta_network.systems_links
                            if lk.link_type == "transmission"]

        # Inject inter-system links
        for link in electrical_links:
            if len(link.systems) < 2:
                continue
            sa, sb = link.systems[0], link.systems[1]
            if sa not in offsets or sb not in offsets:
                continue
            off_a, off_b = offsets[sa], offsets[sb]
            for idx, (na, nb) in enumerate(link.connections):
                cap = link.existing_capacity_mw[idx] if idx < len(link.existing_capacity_mw) else 0.0
                gi = (off_a + na) * total_nodes + (off_b + nb)
                gj = (off_b + nb) * total_nodes + (off_a + na)
                # Links between the same two nodes add up, as their lines do
                merged_adj[gi] += cap
                merged_adj[gj] += cap

        # --- 3. Merge per-node scalar lists (reserves, losses, …) -------
        def _concat_node_list(attr: str, default=0.0):
            parts = []
            for sys, nc in zip(systems, node_counts):
                arr = getattr(sys.nodes, attr, [])
                if len(arr) >= nc:
                    parts.extend(arr[:nc])
                else:
                    parts.extend(arr + [default] * (nc - len(arr)))
            return parts

        reserve_static = _concat_node_list("reserve_static")
        reserve_dynamic = _concat_node_list("reserve_dynamic")
        reserve_duration = _concat_node_list("reserve_duration", default=1)
        losses = _concat_node_list("losses")
        # transference_* are per-node vectors (Julia indexes by [i])
        trans_inv_cost = _concat_node_list("transference_invest_cost")
        trans_inv_max = _concat_node_list("transference_invest_max")
        trans_lead_time = _concat_node_list("transference_lead_time", default=0)

        # Concat node names / coordinates
        node_names: list[str] = []
        node_coords = []
        for sname, sys, nc in zip(sys_names, systems, node_counts):
            nn = sys.nodes.node_names or [f"{sname}_n{i}" for i in range(nc)]
            node_names.extend(nn[:nc])
            nc_coords = sys.nodes.node_coordinates or []
            node_coords.extend(nc_coords[:nc] if nc_coords else [None] * nc)
        node_coords_clean = node_coords if any(c is not None for c in node_coords) else None

        merged_nodes = NodeConfig(
            num_nodes=total_nodes,
            nodes_connections=merged_adj,
            reserve_static=reserve_static,
            reserve_dynamic=reserve_dynamic,
            reserve_duration=reserve_duration,
            losses=losses,
            transference_invest_cost=trans_inv_cost,
            transference_invest_max=trans_inv_max,
            transference_lead_time=trans_lead_time,
            node_names=node_names,
            node_coordinates=node_coords_clean,
        )
        corridor_invest = _link_investment(electrical_links, offsets)
        merged_nodes._corridor_invest = corridor_invest

        # --- 4. Helper: pad a per-node list for a given system ----------
        def _pad(arr: list, sys_idx: int, default=0.0) -> list:
            """Return a list of length *total_nodes* with *arr* placed at
            the correct offset for system *sys_idx*.

            A length-1 *arr* on a multi-node system is broadcast to all of
            that system's nodes (scalar-per-node convention).  Without this,
            per-node arrays authored as a single value (common when a
            single-node template is reused for a multi-node system) stay
            length 1 and trigger downstream BoundsErrors in the Julia
            master/operational models that index them per node/bus.
            """
            nc = node_counts[sys_idx]
            off = offsets[sys_names[sys_idx]]
            if len(arr) == 1 and nc > 1:
                arr = list(arr) * nc
            out = [default] * total_nodes
            for k in range(min(len(arr), nc)):
                out[off + k] = arr[k]
            return out

        def _pad_int(arr: list, sys_idx: int, default=0) -> list:
            return [int(v) for v in _pad(arr, sys_idx, default)]

        # Each subsystem was built independently by the Grid Builder, so their
        # bus_id namespaces overlap (e.g. two of them both have
        # 'bus_2190'). Merging them into one SystemConfig requires globally
        # unique bus_ids, so namespace each subsystem's bus_id by its system
        # name. Applied only for a genuine multi-system merge so single-system
        # runs keep their original bus_ids. EVERY string reference to a bus_id
        # (generator/battery bus_id_per_node, gui_layout bus positions, and the
        # buses list itself) gets this same transform.
        multi_sys = len(systems) > 1

        def _uniq_bus_id(sname: str, bid):
            return f"{sname}__{bid}" if (multi_sys and bid is not None) else bid

        # --- 5. Merge generators ----------------------------------------
        merged_gens: dict[str, GeneratorConfig] = {}
        for si, (sname, sys) in enumerate(zip(sys_names, systems)):
            sys_off = offsets[sname]
            for gkey, gen in sys.generators.items():
                new_key = f"{sname}__{gkey}"
                d = gen.model_dump(by_alias=True)
                # Pad every per-node list field
                for field_name, field_info in GeneratorConfig.model_fields.items():
                    alias = field_info.alias or field_name
                    val = d.get(alias, d.get(field_name))
                    if isinstance(val, list) and len(val) in (1, node_counts[si]):
                        if field_name == "num_units":
                            # At least one unit everywhere (no capacity there)
                            d[alias if alias in d else field_name] = _pad_int(val, si, 1)
                        elif field_name in ("life_time", "initial_age", "in_service_year",
                                            "min_up", "min_down"):
                            d[alias if alias in d else field_name] = _pad_int(val, si)
                        else:
                            d[alias if alias in d else field_name] = _pad(val, si)
                # Shift bus_id_per_node keys by system offset so the per-node
                # bus mapping points at the merged-system indices, and namespace
                # its bus_id values to match the renamed buses.
                bipn = d.get("bus_id_per_node")
                if isinstance(bipn, dict):
                    d["bus_id_per_node"] = {
                        int(k) + sys_off: _uniq_bus_id(sname, v)
                        for k, v in bipn.items()
                    }
                d["name"] = f"{sname}/{gen.name}"
                # The reservoir it discharges into goes by its new name too
                if gen.cascade_downstream:
                    d["cascade_downstream"] = f"{sname}/{gen.cascade_downstream}"
                # Each system has its own life-extension switch
                if gen.life_extension is None:
                    d["life_extension"] = sys.life_extension
                merged_gens[new_key] = GeneratorConfig(**d)

        # --- 6. Merge batteries -----------------------------------------
        merged_bats: dict[str, BatteryConfig] = {}
        for si, (sname, sys) in enumerate(zip(sys_names, systems)):
            sys_off = offsets[sname]
            for bkey, bat in sys.batteries.items():
                new_key = f"{sname}__{bkey}"
                d = bat.model_dump(by_alias=True)
                for field_name, field_info in BatteryConfig.model_fields.items():
                    alias = field_info.alias or field_name
                    val = d.get(alias, d.get(field_name))
                    if isinstance(val, list) and len(val) in (1, node_counts[si]):
                        if field_name in ("life_time", "initial_age", "in_service_year",
                                          "min_up", "min_down"):
                            d[alias if alias in d else field_name] = _pad_int(val, si)
                        else:
                            d[alias if alias in d else field_name] = _pad(val, si)
                bipn = d.get("bus_id_per_node")
                if isinstance(bipn, dict):
                    d["bus_id_per_node"] = {
                        int(k) + sys_off: _uniq_bus_id(sname, v)
                        for k, v in bipn.items()
                    }
                d["name"] = f"{sname}/{bat.name}"
                if bat.life_extension is None:
                    d["life_extension"] = sys.life_extension
                merged_bats[new_key] = BatteryConfig(**d)

        # --- 7. Merge technologies (investment candidates) --------------
        merged_techs: dict[str, TechnologyConfig] = {}
        for si, (sname, sys) in enumerate(zip(sys_names, systems)):
            for tkey, tech in sys.technologies.items():
                new_key = f"{sname}__{tkey}"
                d = tech.model_dump(by_alias=True)
                for field_name, field_info in TechnologyConfig.model_fields.items():
                    alias = field_info.alias or field_name
                    val = d.get(alias, d.get(field_name))
                    if isinstance(val, list) and len(val) in (1, node_counts[si]):
                        if field_name in ("min_up", "min_down"):
                            d[alias if alias in d else field_name] = _pad_int(val, si)
                        else:
                            d[alias if alias in d else field_name] = _pad(val, si)
                d["name"] = f"{sname}/{tech.name}"
                merged_techs[new_key] = TechnologyConfig(**d)

        # --- 8. Merge battery technologies ------------------------------
        merged_bat_techs: dict[str, BatteryTechnologyConfig] = {}
        for si, (sname, sys) in enumerate(zip(sys_names, systems)):
            for btkey, bt in sys.battery_technologies.items():
                new_key = f"{sname}__{btkey}"
                d = bt.model_dump(by_alias=True)
                for field_name, field_info in BatteryTechnologyConfig.model_fields.items():
                    alias = field_info.alias or field_name
                    val = d.get(alias, d.get(field_name))
                    if isinstance(val, list) and len(val) in (1, node_counts[si]):
                        d[alias if alias in d else field_name] = _pad(val, si)
                d["name"] = f"{sname}/{bt.name}"
                merged_bat_techs[new_key] = BatteryTechnologyConfig(**d)

        # --- 8b. Auto-assign technology to generators/batteries that lack it
        # Build fuel → tech_key lookup from each system's technologies
        fuel_to_tech_key: dict[str, dict[str, str]] = {}  # {sname: {fuel: tech_key}}
        for sname, sys in zip(sys_names, systems):
            fuel_map: dict[str, str] = {}
            for tkey, tech in sys.technologies.items():
                if tech.fuel and tech.fuel not in fuel_map:
                    fuel_map[tech.fuel] = tkey
            fuel_to_tech_key[sname] = fuel_map

        for gkey, gen in merged_gens.items():
            if gen.technology is None and gen.fuel:
                # Extract system name from merged key "SystemName__original_key"
                sname = gkey.split("__", 1)[0]
                tech_key = fuel_to_tech_key.get(sname, {}).get(gen.fuel)
                if tech_key:
                    gen.technology = tech_key

        # For batteries: match to battery_technologies by name keywords
        for bkey, bat in merged_bats.items():
            if getattr(bat, "technology", None) is None:
                sname = bkey.split("__", 1)[0]
                sys_bt = {k: v for k, v in merged_bat_techs.items()
                          if k.startswith(f"{sname}__")}
                if len(sys_bt) == 1:
                    # Only one battery technology → assign it
                    bat.technology = next(iter(sys_bt)).split("__", 1)[-1]

        # --- 9. Merge scalar / system-level settings --------------------
        # Use first system as base for scalar settings, override where
        # appropriate (e.g. take the most conservative thresholds).
        base = systems[0]

        # Merge fuels from all systems (union)
        merged_fuels = {}
        for sys in systems:
            merged_fuels.update(sys.fuels)

        # CO2 budget: each system keeps its own budget and violation
        # penalty over its own nodes (the dispatch adds one constraint per
        # system). The merged ``co2_budget`` is only their total, for display.
        co2_by_system: list = []
        if len(systems) > 1:
            for sname, sys, nc in zip(sys_names, systems, node_counts):
                co2_by_system.append(SystemCO2Budget(
                    system=sname,
                    first_node=offsets[sname],
                    num_nodes=nc,
                    enabled=sys.co2_budget.enabled,
                    annual_budget=sys.co2_budget.annual_budget,
                    violation_penalty=sys.penalties.co2_budget_violation,
                ))
            merged_co2_budget = CO2BudgetConfig(
                enabled=any(b.enabled for b in co2_by_system),
                annual_budget=sum(b.annual_budget for b in co2_by_system if b.enabled),
            )
        else:
            merged_co2_budget = base.co2_budget

        # Each system keeps its own penalties and fuels over its nodes
        # (merged_systems). The merged block has the highest of each penalty,
        # the price of a shortfall that several systems share, and the last
        # system's data of each fuel.
        merged_systems = [
            MergedSystem(system=sname, first_node=offsets[sname], num_nodes=nc,
                         penalties=sys.penalties, fuels=sys.fuels)
            for sname, sys, nc in zip(sys_names, systems, node_counts)] if multi_sys else []
        if multi_sys:
            _warn_shared_settings(sys_names, systems)
        merged_penalties_d = base.penalties.model_dump()
        for sys in systems[1:]:
            pd2 = sys.penalties.model_dump()
            for k, v in pd2.items():
                if isinstance(v, (int, float)) and v > merged_penalties_d.get(k, 0):
                    merged_penalties_d[k] = v

        # Merge EV / rooftop arrays (concat per-node). A rooftop potential
        # a system leaves unset is None (rooftex's potential at that node);
        # a system without rooftop solar gets 0 at its nodes.
        merged_ev_soc: list[float] = []
        merged_rooftop_potential: list[Optional[float]] = []
        for si, (sys, nc) in enumerate(zip(systems, node_counts)):
            soc = sys.ev_initial_soc or []
            # Nodes without a value start at the dispatch default (80 %)
            merged_ev_soc.extend(soc[:nc] if len(soc) >= nc else soc + [0.8] * (nc - len(soc)))
            if not (sys.sim_rooftop and sys.rooftop_solar_config is not None):
                merged_rooftop_potential.extend([0.0] * nc)
                continue
            rp = list(sys.rooftop_max_potential or [])[:nc]
            merged_rooftop_potential.extend(rp + [None] * (nc - len(rp)))
        if all(v is None for v in merged_rooftop_potential):
            merged_rooftop_potential = []

        # Merge rooftop_solar_config: take the first non-empty config as the
        # template and concat per-node arrays across systems. A system that
        # leaves a list unset gets None at its nodes, which the rooftop
        # generator resolves to rooftex's defaults; a list no system sets
        # stays unset.
        merged_rooftop_solar_config = None
        rooftop_template = next((s.rooftop_solar_config for s in systems
                                 if s.rooftop_solar_config is not None), None)
        if rooftop_template is not None:
            rsc_d = rooftop_template.model_dump()
            for list_field in ('systems_per_node', 'avg_system_size', 'initial_adoption'):
                if not any(getattr(s.rooftop_solar_config, list_field, None)
                           for s in systems if s.rooftop_solar_config is not None):
                    rsc_d[list_field] = None
                    continue
                merged_list: list = []
                for sys, nc in zip(systems, node_counts):
                    src_cfg = sys.rooftop_solar_config
                    src_list = list(getattr(src_cfg, list_field, []) or [])[:nc] if src_cfg else []
                    # A short list repeats its last value, as rooftex does
                    pad = src_list[-1] if src_list else None
                    merged_list.extend(src_list + [pad] * (nc - len(src_list)))
                rsc_d[list_field] = merged_list
            # max_adoption / adoption_rates are keyed by adoption scenario
            # ("low", "medium", "high"), not by node: the merged run has one
            # rooftop configuration, so the first system that sets one wins.
            for dict_field in ('max_adoption', 'adoption_rates'):
                set_by = [(sname, dict(getattr(sys.rooftop_solar_config, dict_field)))
                          for sname, sys in zip(sys_names, systems)
                          if sys.rooftop_solar_config is not None
                          and getattr(sys.rooftop_solar_config, dict_field, None)]
                rsc_d[dict_field] = set_by[0][1] if set_by else None
                ignored = [sname for sname, d in set_by[1:] if d != set_by[0][1]]
                if ignored:
                    logger.warning(
                        f"rooftop_solar_config.{dict_field} differs between systems; "
                        f"the merged run uses {set_by[0][0]!r}'s and ignores "
                        f"{', '.join(repr(s) for s in ignored)}'s")
            merged_rooftop_solar_config = rooftop_template.__class__(**rsc_d)

        # Merge EV categories / quantities (pad per-node arrays)
        merged_ev_categories = {}
        merged_ev_quantity: dict[str, list[int]] = {}
        merged_base_patterns: dict[str, list[float]] = {}
        for si, (sname, sys, nc) in enumerate(zip(sys_names, systems, node_counts)):
            for cat_key, cat_val in (sys.ev_categories or {}).items():
                if cat_key not in merged_ev_categories:
                    merged_ev_categories[cat_key] = cat_val
            for cat_key, qty_list in (sys.ev_quantity or {}).items():
                if cat_key not in merged_ev_quantity:
                    merged_ev_quantity[cat_key] = [0] * total_nodes
                for k in range(min(len(qty_list), nc)):
                    merged_ev_quantity[cat_key][offsets[sname] + k] = qty_list[k]
            for cat_key, pat in (sys.base_patterns or {}).items():
                if cat_key not in merged_base_patterns:
                    merged_base_patterns[cat_key] = pat

        # Merge sector_distribution (re-index by global node)
        merged_sector_dist: dict[int, dict[str, float]] = {}
        for si, (sname, sys, nc) in enumerate(zip(sys_names, systems, node_counts)):
            for local_node, sectors in (sys.sector_distribution or {}).items():
                merged_sector_dist[offsets[sname] + int(local_node)] = sectors

        # Merge electric_demand sector configs (union)
        merged_electric_demand = {}
        for sys in systems:
            merged_electric_demand.update(sys.electric_demand or {})

        # --- 9b. Merge bus-level network for operational dispatch ----------
        # The master problem uses node-level only (adjacency matrix from
        # section 2).  The operational phase uses the full bus-level network
        # (buses, transmission_lines_geo, transformers) for DC-OPF.
        from esfex.config.schema import (
            TransmissionLineGeo, TransformerConfig, BusConfig,
        )

        merged_buses: list[BusConfig] = []
        bus_offsets: dict[str, int] = {}
        bus_cum = 0
        for sname, sys, nc in zip(sys_names, systems, node_counts):
            bus_offsets[sname] = bus_cum
            sys_buses = sys.buses or []
            node_off = offsets[sname]
            for bus in sys_buses:
                merged_buses.append(bus.model_copy(update={
                    'parent_node': bus.parent_node + node_off,
                    'bus_id': _uniq_bus_id(sname, bus.bus_id),
                }))
            bus_cum += len(sys_buses)

        # A line id or transformer name that several systems use gets its
        # system's name in front: an outage or an interface of one system
        # would name the others' too
        owners = {kind: Counter(name for sys in systems for name in {
                      getattr(br, key) for br in getattr(sys, items) or []})
                  for kind, key, items in (("line", "line_id", "transmission_lines_geo"),
                                           ("transformer", "name", "transformers"))}

        def _uniq_branch(sname: str, kind: str, name):
            return f"{sname}__{name}" if name is not None and owners[kind][name] > 1 else name

        merged_lines_geo: list[TransmissionLineGeo] = []
        for sname, sys, nc in zip(sys_names, systems, node_counts):
            node_off = offsets[sname]
            bus_off = bus_offsets[sname]
            for line in (sys.transmission_lines_geo or []):
                merged_lines_geo.append(line.model_copy(update={
                    'line_id': _uniq_branch(sname, "line", line.line_id),
                    'from_node': line.from_node + node_off,
                    'to_node': line.to_node + node_off,
                    'from_bus': (line.from_bus + bus_off) if line.from_bus is not None else None,
                    'to_bus': (line.to_bus + bus_off) if line.to_bus is not None else None,
                }))

        # Inter-system links as transmission lines, between the buses their
        # endpoints name or, without one, the first bus of each node.
        # PowerSystemAdapter._build_transmission_lines silently skips lines
        # whose from_bus/to_bus are None (see adapters.py: "if from_bus is
        # not None and to_bus is not None"). Without explicit bus indices
        # the DC OPF never sees the inter-system edge and the
        # cross-system flow is silently zero.
        first_bus_of_node: dict[int, int] = {}
        for bus_idx, bus in enumerate(merged_buses):
            first_bus_of_node.setdefault(bus.parent_node, bus_idx)

        def _link_bus(link, idx: int, side: int, node: int):
            """Merged bus index of one end of a link's connection."""
            sname = link.systems[side]
            ends = link.endpoints[idx] if idx < len(link.endpoints) else []
            ref = ends[side] if side < len(ends) else None
            if ref and ref.get("element_type") == "bus":
                for k, bus in enumerate(config.systems[sname].buses or []):
                    if bus.bus_id == ref.get("element_id") and bus.parent_node == node:
                        return bus_offsets[sname] + k
                logger.warning(
                    f"Inter-system link {link.systems[0]}-{link.systems[1]}: {sname} has no bus "
                    f"{ref.get('element_id')!r} in node {node}; the link joins the node's first bus.")
            return first_bus_of_node.get(offsets[sname] + node)

        def _own(values, idx: int):
            """The link's own value, None when it gives none (the Studio
            writes 0 or an empty text for a field left blank)."""
            return (values[idx] or None) if idx < len(values) else None

        link_line_ids: set[str] = set()
        for link in electrical_links:
            if len(link.systems) < 2:
                continue
            sa, sb = link.systems[0], link.systems[1]
            if sa not in offsets or sb not in offsets:
                continue
            off_a, off_b = offsets[sa], offsets[sb]
            for idx, (na, nb) in enumerate(link.connections):
                cap = link.existing_capacity_mw[idx] if idx < len(link.existing_capacity_mw) else 0.0
                dist = link.distance_km[idx] if idx < len(link.distance_km) else 0.0
                cost_km = link.cost_per_mw_km[idx] if idx < len(link.cost_per_mw_km) else 0.0
                x_pu = link.reactance_pu[idx] if idx < len(link.reactance_pu) else None
                r_pu = link.resistance_pu[idx] if idx < len(link.resistance_pu) else None
                global_node_a = off_a + na
                global_node_b = off_b + nb
                from_bus_idx = _link_bus(link, idx, 0, na)
                to_bus_idx = _link_bus(link, idx, 1, nb)
                # Several links between the same two systems each restart idx
                line_id = f"link_{sa}_{sb}_{idx}"
                k = 2
                while line_id in link_line_ids:
                    line_id = f"link_{sa}_{sb}_{idx}_{k}"
                    k += 1
                link_line_ids.add(line_id)
                merged_lines_geo.append(TransmissionLineGeo(
                    line_id=line_id,
                    from_node=global_node_a,
                    to_node=global_node_b,
                    from_bus=from_bus_idx,
                    to_bus=to_bus_idx,
                    capacity_mw=cap,
                    length_km=dist,
                    reactance_pu=x_pu,
                    resistance_pu=r_pu,
                    voltage_kv=_own(link.voltage_kv, idx),
                    line_type=_own(link.line_type, idx),
                    reactance_per_km=_own(link.reactance_per_km, idx),
                    susceptance_pu=_own(link.susceptance_pu, idx),
                    num_circuits=_own(link.num_circuits, idx) or 1,
                    frequency_hz=_own(link.frequency_hz, idx) or 50.0,
                    current_type=_own(link.current_type, idx) or "AC",
                    # The link's flow cost (length × cost per MWh), as in the master
                    cost_per_mw_km=max(0.0, float(cost_km)),
                ))

        # A system without per-line data is wired by its nodes_connections.
        # Once the merged network has any line, the dispatch builds its
        # network from lines only, so turn those connections into lines
        # (same reactance and R/X ratio the adjacency fallback uses).
        if merged_lines_geo:
            dc = base.dc_power_flow
            s_base = system_s_base(base)
            r_to_x = getattr(dc, 'default_r_to_x_ratio', 0.1)
            for sname, sys, nc in zip(sys_names, systems, node_counts):
                if sys.transmission_lines_geo:
                    continue
                off = offsets[sname]
                conn = sys.nodes.nodes_connections
                dist = sys.fuel_transport_distances or []
                for i in range(nc):
                    for j in range(i + 1, nc):
                        cap = max(conn[i * nc + j], conn[j * nc + i])
                        fb = first_bus_of_node.get(off + i)
                        tb = first_bus_of_node.get(off + j)
                        if cap <= 0 or fb is None or tb is None:
                            continue
                        d = float(dist[i][j]) if i < len(dist) and j < len(dist[i]) else 0.0
                        x = derived_reactance_pu(d, None, dc, s_base)
                        merged_lines_geo.append(TransmissionLineGeo(
                            line_id=f"{sname}_node_link_{i}_{j}",
                            from_node=off + i,
                            to_node=off + j,
                            from_bus=fb,
                            to_bus=tb,
                            capacity_mw=cap,
                            length_km=d,
                            reactance_pu=x,
                            resistance_pu=x * r_to_x,
                        ))

        merged_transformers: list[TransformerConfig] = []
        for sname, sys, nc in zip(sys_names, systems, node_counts):
            node_off = offsets[sname]
            bus_off = bus_offsets[sname]
            for trafo in (sys.transformers or []):
                merged_transformers.append(trafo.model_copy(update={
                    'name': _uniq_branch(sname, "transformer", trafo.name),
                    'from_node': trafo.from_node + node_off,
                    'to_node': trafo.to_node + node_off,
                    'from_bus': (trafo.from_bus + bus_off) if trafo.from_bus is not None else None,
                    'to_bus': (trafo.to_bus + bus_off) if trafo.to_bus is not None else None,
                }))

        merged_interfaces = [
            interface.model_copy(update=dict(
                name=f"{sname}__{interface.name}" if multi_sys else interface.name,
                lines={_uniq_branch(sname, "line", k): d for k, d in interface.lines.items()},
                transformers={_uniq_branch(sname, "transformer", k): d
                              for k, d in interface.transformers.items()}))
            for sname, sys in zip(sys_names, systems) for interface in sys.transmission_interfaces]

        # --- 9c. Merge gui_layout for physical bus assignment ------------
        # The operational DC-OPF anchors each generator/battery to its real
        # physical bus via Haversine snap to the nearest in-node bus
        # (_resolve_element_bus_mapping Source 3).  That needs each system's
        # per-instance lat/lon, re-keyed to the merged unit-key/node-index
        # scheme: gen keys "{unit}_n{local}" → "{sname}__{unit}_n{local+off}"
        # to match merged_gens keys ("{sname}__{unit}") and the padded
        # per-node rated_power index (local + node offset).  Bus positions are
        # re-keyed with the same per-system bus_id namespacing as the buses.
        import re as _re_gl
        merged_gui_layout: dict = {
            "generators": {}, "batteries": {}, "buses": {}, "transformers": {},
        }
        for sname, sys in zip(sys_names, systems):
            node_off = offsets[sname]
            gl = sys.gui_layout or {}
            for bid, pos in (gl.get("buses") or {}).items():
                merged_gui_layout["buses"][_uniq_bus_id(sname, bid)] = pos
            for grp in ("generators", "batteries"):
                for ekey, pos in (gl.get(grp) or {}).items():
                    m = _re_gl.match(r"^(.*)_n(\d+)$", str(ekey))
                    if m:
                        unit, ln = m.group(1), int(m.group(2))
                        nk = f"{sname}__{unit}_n{ln + node_off}"
                    else:
                        nk = f"{sname}__{ekey}"
                    merged_gui_layout[grp][nk] = pos

        # --- 9b. Merge fuel infrastructure (entries, storage, pipelines, NE demand) ----
        # Per-system fuel_entry_points / fuel_infrastructure use *local* node
        # indices (0..nc-1 inside each system). The merged operational/master
        # configs live in a single namespace 0..total_nodes-1, so we must shift
        # each entry's `node` (and pipelines' `from_node`/`to_node`) by the
        # system offset; otherwise PrimaryEnergyAdapter sees an empty fuel
        # network for everything but the first system and every thermal plant
        # ends up CF=0 → ~70% load shed in multi-system runs.
        from esfex.config.schema import (
            FuelInfrastructureConfig as _FIC,
            FuelEntryPointConfig as _FEPC,
            NonElectricDemandConfig as _NEDC,
        )
        merged_fuel_entries: list[_FEPC] = []
        merged_storage: dict[str, dict] = {}
        merged_pipelines: dict[str, dict] = {}
        merged_ne_demand: dict[str, _NEDC] = {}
        merged_ne_growth: dict[str, float] = {}
        for sname, sys in zip(sys_names, systems):
            sys_off = offsets[sname]
            for fe in (sys.fuel_entry_points or []):
                shifted = fe.model_copy(deep=True)
                shifted.node = fe.node + sys_off
                merged_fuel_entries.append(shifted)
            fi = sys.fuel_infrastructure
            if fi is not None:
                for fac_key, fac_data in (fi.storage_facilities or {}).items():
                    new_fac = dict(fac_data) if isinstance(fac_data, dict) else dict(fac_data.__dict__)
                    new_fac['node'] = int(new_fac.get('node') or 0) + sys_off
                    merged_storage[f"{sname}__{fac_key}"] = new_fac
                for route_key, route_data in (fi.transport_pipelines or {}).items():
                    new_route = dict(route_data) if isinstance(route_data, dict) else dict(route_data.__dict__)
                    for k in ('from_node', 'to_node', 'node'):
                        if k in new_route and new_route[k] is not None:
                            new_route[k] = int(new_route[k]) + sys_off
                    # One without nodes stands for every route of its system
                    new_route['_system_nodes'] = list(range(sys_off, sys_off + sys.num_nodes))
                    merged_pipelines[f"{sname}__{route_key}"] = new_route
            for fuel_name, ne_cfg in (sys.non_electric_demand or {}).items():
                if fuel_name not in merged_ne_demand:
                    merged_ne_demand[fuel_name] = ne_cfg.model_copy(deep=True)
                    merged_ne_demand[fuel_name].demand = [0] * total_nodes
                src = ne_cfg.demand or []
                tgt = merged_ne_demand[fuel_name].demand
                for local_n, val in enumerate(src):
                    g = local_n + sys_off
                    if 0 <= g < total_nodes:
                        tgt[g] = val
            for fuel_name, gr in (sys.non_electric_demand_growth or {}).items():
                merged_ne_growth.setdefault(fuel_name, gr)
        merged_fuel_infra = _FIC(
            storage_facilities=merged_storage,
            transport_pipelines=merged_pipelines,
        )

        # --- 9d. Remaining system-level settings -----------------------------
        # Everything here used to fall back to schema defaults in the merged
        # config, so any run with more than one node silently lost converters,
        # electrolyzers, fuel sources, custom constraints, scheduled
        # interruptions and the frequency / reserve / storage scalars. Node and
        # bus indices are shifted like the buses above; equipment keys follow
        # the merged ``{system}__{key}`` scheme of generators and batteries.
        from esfex.config.schema import ElectrolyzerConfig, PrimaryEnergySourceConfig

        # Scalars: first system wins (_warn_shared_settings says it)
        base_scalars = {f: getattr(base, f) for f in _FREQUENCY_SCALARS + _BASE_SCALARS}

        def _shift_ends(obj, node_off: int, bus_off: int):
            upd = {"from_node": obj.from_node + node_off,
                   "to_node": obj.to_node + node_off}
            for k in ("from_bus", "to_bus"):
                v = getattr(obj, k)
                upd[k] = v + bus_off if v is not None else None
            return obj.model_copy(update=upd)

        merged_acdc: list = []
        merged_freq: list = []
        for sname, sys in zip(sys_names, systems):
            node_off, bus_off = offsets[sname], bus_offsets[sname]
            merged_acdc.extend(_shift_ends(c, node_off, bus_off)
                               for c in (sys.acdc_converters or []))
            merged_freq.extend(_shift_ends(c, node_off, bus_off)
                               for c in (sys.freq_converters or []))

        def _pad_node_lists(obj, model, si: int):
            """Copy of *obj* with every per-node list placed at system *si*."""
            upd = {}
            for f in model.model_fields:
                val = getattr(obj, f)
                if isinstance(val, list) and len(val) in (1, node_counts[si]):
                    is_int = f in ("life_time", "initial_age")
                    upd[f] = _pad_int(val, si) if is_int else _pad(val, si)
            return obj.model_copy(update=upd)

        merged_electrolyzers: dict[str, ElectrolyzerConfig] = {}
        for si, (sname, sys) in enumerate(zip(sys_names, systems)):
            for ekey, elz in (sys.electrolyzers or {}).items():
                merged_electrolyzers[f"{sname}__{ekey}"] = _pad_node_lists(
                    elz, ElectrolyzerConfig, si)

        # Fuel sources are keyed by fuel, so systems sharing a fuel fill their
        # own node range of one entry; scalar fields come from the first.
        _pe_node_fields = ("max_availability", "import_cost",
                           "storage_capacity", "initial_storage_level")
        merged_pe: dict[str, PrimaryEnergySourceConfig] = {}
        for si, (sname, sys) in enumerate(zip(sys_names, systems)):
            off, nc = offsets[sname], node_counts[si]
            for fuel, pe in (sys.primary_energy_sources or {}).items():
                if fuel not in merged_pe:
                    merged_pe[fuel] = pe.model_copy(update={
                        f: [0.0] * total_nodes for f in _pe_node_fields})
                for f in _pe_node_fields:
                    padded = _pad(list(getattr(pe, f)), si)
                    getattr(merged_pe[fuel], f)[off:off + nc] = padded[off:off + nc]

        merged_ftd: list[list[float]] = []
        if any(s.fuel_transport_distances for s in systems):
            merged_ftd = [[0.0] * total_nodes for _ in range(total_nodes)]
            for sname, sys, nc in zip(sys_names, systems, node_counts):
                off = offsets[sname]
                for i, row in enumerate((sys.fuel_transport_distances or [])[:nc]):
                    for j, v in enumerate(row[:nc]):
                        merged_ftd[off + i][off + j] = float(v)

        merged_routes: list[dict] = []
        for sname, sys in zip(sys_names, systems):
            off = offsets[sname]
            for route in (sys.fuel_transport_routes or []):
                r = dict(route)
                for k in ("from_node", "to_node"):
                    if r.get(k) is not None:
                        r[k] = int(r[k]) + off
                merged_routes.append(r)
        _check_fuel_link_units(config.meta_network.systems_links, config.systems)
        merged_routes.extend(_fuel_link_routes(config.meta_network.systems_links, offsets))

        merged_conv_techs: dict = {}
        merged_seasonal: dict = {}
        merged_gui_techs: dict = {}
        for sname, sys in zip(sys_names, systems):
            for ckey, ct in (sys.conversion_technologies or {}).items():
                merged_conv_techs[ckey] = ct.model_copy(update={"units": {
                    f"{sname}__{u}": frac for u, frac in ct.units.items()}})
            merged_seasonal.update(sys.seasonal_factors or {})
            merged_gui_techs.update(sys.gui_technologies or {})

        # Custom constraints name equipment by key and address buses, nodes
        # and lines by integer index; both must follow the merge. Index
        # positions per variable mirror ``resolve_term`` in user_constraints.jl.
        # variable -> (position, the system's equipment that it names)
        _cc_name_axes = {
            "gen_output": (0, "generators"), "bat_charge": (0, "batteries"),
            "bat_discharge": (0, "batteries"), "bat_soc": (0, "batteries"),
            "tech_investment": (1, "technologies"),
            "bat_tech_power_investment": (1, "battery_technologies"),
            "bat_tech_capacity_investment": (1, "battery_technologies"),
        }
        _cc_node_axes = {
            "curtailment": {0}, "tech_investment": {2},
            "bat_tech_power_investment": {2},
            "bat_tech_capacity_investment": {2},
            "transfer_investment": {1, 2},
        }
        _cc_bus_axes = {"load_shed": {0}, "power_flow": {0, 1}}

        def _remap_term(term, sname: str, sys: SystemConfig):
            name_pos, equipment = _cc_name_axes.get(term.variable, (None, None))
            index = []
            for pos, entry in enumerate(term.index):
                if entry == "all" or entry == -1:
                    index.append(entry)
                elif pos == name_pos:
                    # A number that is no key is a position in the system's own list
                    keys = list(getattr(sys, equipment) or ())
                    if (isinstance(entry, int) and str(entry) not in keys
                            and 1 <= entry <= len(keys)):
                        entry = keys[entry - 1]
                    index.append(f"{sname}__{entry}")
                elif pos in _cc_node_axes.get(term.variable, ()):
                    index.append(int(entry) + offsets[sname])
                elif pos in _cc_bus_axes.get(term.variable, ()):
                    index.append(int(entry) + bus_offsets[sname])
                else:
                    index.append(entry)
            return term.model_copy(update={"index": index})

        merged_custom: list = []
        for sname, sys in zip(sys_names, systems):
            for cc in (sys.custom_constraints or []):
                merged_custom.append(cc.model_copy(update={
                    "name": f"{sname}__{cc.name}" if multi_sys else cc.name,
                    "terms": [_remap_term(t, sname, sys) for t in cc.terms],
                }))

        # Interruptions address generators, batteries and electrolyzers by
        # key (renamed above), lines and transformers by their own id (renamed
        # above where two systems share it), converters and fuel routes by
        # theirs (kept) and fuel tanks by fuel and node: a tank
        # window without a node covers only its own system's nodes.
        _outage_keyed = {"generator", "battery", "electrolyzer"}
        merged_outages: list = []
        for sname, sys, nc in zip(sys_names, systems, node_counts):
            off = offsets[sname]
            for ow in (sys.outage_schedule or []):
                if ow.element_type in _outage_keyed:
                    ow = ow.model_copy(update={
                        "element_id": f"{sname}__{ow.element_id}",
                        "node": None if ow.node is None else ow.node + off})
                elif ow.element_type in ("line", "transformer"):
                    ow = ow.model_copy(update={
                        "element_id": _uniq_branch(sname, ow.element_type, ow.element_id)})
                elif ow.element_type == "fuel_storage":
                    nodes = range(nc) if ow.node is None else [ow.node]
                    merged_outages.extend(ow.model_copy(update={"node": n + off})
                                          for n in nodes)
                    continue
                merged_outages.append(ow)

        # Development zones: technology and unit keys follow the merged
        # ``{system}__{key}`` scheme; a target bus is shifted like the buses.
        merged_zones: list = []
        for sname, sys in zip(sys_names, systems):
            for zone in (sys.development_zones or []):
                tb = zone.target_bus
                if tb is not None:
                    if sys.buses:
                        tb = tb + bus_offsets[sname]
                    elif not merged_buses:
                        tb = tb + offsets[sname]   # one implicit bus per node
                    else:
                        tb = None
                merged_zones.append(zone.model_copy(update={
                    "name": f"{sname}__{zone.name}" if multi_sys else zone.name,
                    "target_bus": tb,
                    "allowed_generators": (
                        [f"{sname}__{k}" for k in zone.allowed_generators]
                        if zone.allowed_generators is not None else None),
                    "allowed_technologies": (
                        {f"{sname}__{k}": v for k, v in zone.allowed_technologies.items()}
                        if zone.allowed_technologies is not None else None),
                }))

        # --- 10. Build merged SystemConfigs --------------------------------
        # Common kwargs shared by both master (node-level) and operational
        # (bus-level) versions of the merged config.
        common_kwargs = dict(
            name="_".join(sys_names),
            demand_path=None,
            demand_scale=1.0,
            # Every merged unit carries its own system's switch
            life_extension=any(s.life_extension for s in systems),
            sim_rooftop=any(s.sim_rooftop for s in systems),
            # Each system keeps its own RE target and increments
            # (_system_re_policy, _re_target_paths); these merged
            # values set no system's target, except for a run of one system
            target_re_penetration=min(s.target_re_penetration for s in systems),
            target_re_penetration_by_year=(
                dict(systems[0].target_re_penetration_by_year) if len(systems) == 1 else {}),
            min_annual_increment=min(s.min_annual_increment for s in systems),
            max_annual_increment=max(s.max_annual_increment for s in systems),
            max_annual_investment=_merged_investment_budget(systems),
            max_annual_operating_cost=_merged_operating_budget(systems),
            budget_scope=_merged_budget_scope(systems),
            nodes=merged_nodes,
            generators=merged_gens,
            batteries=merged_bats,
            technologies=merged_techs,
            battery_technologies=merged_bat_techs,
            fuels=merged_fuels,
            penalties=base.penalties.__class__(**merged_penalties_d),
            merged_systems=merged_systems,
            co2_budget=merged_co2_budget,
            co2_budget_by_system=co2_by_system,
            ev_initial_soc=merged_ev_soc,
            ev_categories=merged_ev_categories,
            ev_quantity=merged_ev_quantity,
            base_patterns=merged_base_patterns,
            electric_demand=merged_electric_demand,
            sector_distribution=merged_sector_dist,
            rooftop_max_potential=merged_rooftop_potential,
            rooftop_solar_config=merged_rooftop_solar_config,
            fuel_entry_points=merged_fuel_entries,
            fuel_infrastructure=merged_fuel_infra,
            non_electric_demand=merged_ne_demand,
            non_electric_demand_growth=merged_ne_growth,
            acdc_converters=merged_acdc,
            freq_converters=merged_freq,
            electrolyzers=merged_electrolyzers,
            primary_energy_sources=merged_pe,
            fuel_transport_distances=merged_ftd,
            fuel_transport_routes=merged_routes,
            conversion_technologies=merged_conv_techs,
            seasonal_factors=merged_seasonal,
            custom_constraints=merged_custom,
            outage_schedule=merged_outages,
            development_zones=merged_zones,
            **base_scalars,
        )

        # Master problem config: node-level network from adjacency matrix.
        # Generate synthetic transmission lines so the master problem DC-OPF
        # can transfer power between nodes (without this, each node is isolated
        # and load shedding dominates the objective).
        # Each link carries the equivalent impedance of the bus-level lines it
        # stands for, so the master's flow split and losses (loss_model)
        # follow the network the dispatch sees. The DC lines of a pair are a
        # link apart: no voltage law ties their flow.
        # A pair of 0 MW whose lines the master may build (a candidate) has
        # its link too, with 0 MW.
        master_lines: list[TransmissionLineGeo] = []
        ac_lines = [ln for ln in merged_lines_geo if ln.current_type != "DC"]
        dc_lines = [ln for ln in merged_lines_geo if ln.current_type == "DC"]
        link_z = _node_link_impedances(ac_lines, merged_buses, base.dc_power_flow,
                                       system_s_base(base), merged_transformers)
        dc_r = _dc_link_resistances(dc_lines, merged_buses)
        pair_mw: dict[tuple[int, int], dict[str, float]] = {}
        for ln in merged_lines_geo:
            mw = pair_mw.setdefault(_node_pair(ln, merged_buses), {})
            mw[ln.current_type] = mw.get(ln.current_type, 0.0) + (ln.capacity_mw or 0.0)
        for tr in merged_transformers:
            mw = pair_mw.setdefault(_node_pair(tr, merged_buses), {})
            mw["AC"] = mw.get("AC", 0.0) + tr.rated_power_mva
        link_flow_cost = _link_flow_costs(electrical_links, offsets)
        for i in range(total_nodes):
            for j in range(i + 1, total_nodes):
                cap = merged_adj[i * total_nodes + j]
                mw = pair_mw.get((i, j), {})
                if cap <= 0:
                    room = (corridor_invest[(i, j)][1] if (i, j) in corridor_invest
                            else max(trans_inv_max[i], trans_inv_max[j]))
                    if not mw or sum(mw.values()) > 0 or room <= 0:
                        continue
                # The pair's MW between its AC and its DC lines, as the
                # dispatch has them; without lines it is an AC connection
                total = sum(mw.values())
                shares = ({kind: v / total for kind, v in mw.items() if v > 0} if total > 0
                          else {"DC": 1.0} if set(mw) == {"DC"} else {"AC": 1.0})
                for kind in sorted(shares):
                    r, x = ((dc_r.get((i, j)), None) if kind == "DC"
                            else link_z.get((i, j), (None, None)))
                    # Master uses one bus per node (num_buses == num_nodes),
                    # so from_bus = from_node and to_bus = to_node.
                    # Without these, convert_transmission_line_data drops
                    # the synthetic node-link → master sees disconnected
                    # nodes and invests as if each were an autonomous island.
                    master_lines.append(TransmissionLineGeo(
                        line_id=(f"node_link_{i}_{j}" if kind == "AC" or len(shares) == 1
                                 else f"node_link_dc_{i}_{j}"),
                        from_node=i,
                        to_node=j,
                        from_bus=i,
                        to_bus=j,
                        capacity_mw=cap * shares[kind],
                        resistance_pu=r,
                        reactance_pu=x,
                        current_type=kind,
                        # Inter-system link: its flow cost per MWh
                        **link_flow_cost.get((i, j), {}),
                    ))

        # The master has one bus per node: a converter joins the nodes of its
        # buses (its nodes when it names no bus), not the dispatch-network
        # buses. One with both ends in one node joins nothing there and the
        # master adapter leaves it out (master_converter_index).
        def _node_of(bus, node):
            return (merged_buses[bus].parent_node
                    if bus is not None and bus < len(merged_buses) else node)

        def _node_ends(convs):
            return [c.model_copy(update={"from_node": _node_of(c.from_bus, c.from_node),
                                         "to_node": _node_of(c.to_bus, c.to_node),
                                         "from_bus": None, "to_bus": None}) for c in convs]

        merged_master = SystemConfig(**{**common_kwargs,
            "acdc_converters": _node_ends(merged_acdc),
            "freq_converters": _node_ends(merged_freq)},
            transmission_lines_geo=master_lines,
            transmission_interfaces=node_link_interfaces(
                merged_interfaces, merged_lines_geo, merged_transformers, merged_buses,
                master_lines),
        )

        # Operational config: full bus-level network for DC-OPF
        merged_operational = SystemConfig(
            **common_kwargs,
            buses=merged_buses,
            transmission_lines_geo=merged_lines_geo,
            transformers=merged_transformers,
            transmission_interfaces=merged_interfaces,
        )
        # Physical bus assignment data (geographic snap source).  Set
        # post-construction to bypass the ``_gui_layout`` pydantic alias.
        merged_operational.gui_layout = merged_gui_layout
        # Studio technology catalog: the fuel-cost fallback of the derived
        # metrics reads it. Same alias workaround (``_technologies``).
        if merged_gui_techs:
            merged_master.gui_technologies = merged_gui_techs
            merged_operational.gui_technologies = merged_gui_techs

        logger.info(
            f"Merged system: {total_nodes} nodes, "
            f"{len(merged_gens)} generators, {len(merged_bats)} batteries, "
            f"{len(merged_techs)} technologies, {len(merged_bat_techs)} battery technologies, "
            f"master network: {len(master_lines)} node-links, "
            f"operational network: {len(merged_buses)} buses, "
            f"{len(merged_lines_geo)} lines, {len(merged_transformers)} transformers"
        )

        return merged_master, merged_operational, offsets

    def run(
        self,
        years: Optional[int] = None,
        start_year: Optional[int] = None,
        master_only: bool = False,
        dispatch_years: Optional[Iterable[int]] = None,
        resume_from: Optional[Union[str, Path]] = None,
        force_resume: bool = False,
        keep_arrays: bool = False,
    ) -> list[YearResults]:
        """
        Run the full simulation.

        The workflow follows the original ESFEX architecture:
        1. STEP 1: Solve MasterProblem ONCE for all years (capacity expansion planning)
        2. STEP 2: Run operational subproblems year-by-year using MasterProblem decisions

        Args:
            years: Number of years to simulate (default: ``DEFAULT_RUN_YEARS`` = 25)
            start_year: Label of the first simulated year. Default: the
                year of ``date_start``. When given, the date labels start
                on ``date_start``'s day and time in this year. It only
                relabels: the data are still read from the first row, and
                the Feb 29 rows dropped are those of the data's own calendar
                (``date_start``).
            master_only: Stop after step 1 (development mode only). The
                decisions, and the master's operation on the days it models
                (``operation``), are left in ``self.master_solution`` and no
                year results are returned.
            dispatch_years: Run the operational dispatch only for these years
                of the horizon (labels); the others are skipped, while every
                year keeps its own data block (year index x 8760 h) and the
                master problem still plans the whole horizon. In
                ``unit_commitment`` mode the first of them is dispatched
                instead of the first horizon year. Default: every year (or
                the ``ESFEX_OPS_ONLY_YEARS`` environment variable).
            resume_from: Results file of an interrupted myopic development
                run to continue (:mod:`esfex.io.checkpoint`): the run starts
                at the first year its checkpoint does not list as completed,
                with the years, start year and dispatch years of that run,
                and appends to that file. *years* and *start_year* may be
                left out (given, they must match).
            force_resume: Resume although the case, its input files or the
                ESFEX version changed since the checkpoint was written (each
                difference is logged as a warning).
            keep_arrays: Keep the hourly results of every dispatched year in
                the returned list. Default: a year's hourly results are
                dropped once the year is in the results file
                (``YearResults.release_arrays``), so the memory of a run
                does not grow with its years; they are read from the file
                (``YearResults.results_file``).

        Returns:
            List of YearResults for each simulated year (resumed: the years
            this call solved): each year's totals and decisions, and with
            *keep_arrays* its hourly results too

        Raises:
            RunAbortedError: the master problem (development mode) found no
                plan, so nothing was dispatched.
            esfex.io.checkpoint.ResumeError: *resume_from* cannot be resumed
                (its ``errors`` say why); nothing was run or written.

        The WARNING and ERROR records logged meanwhile (Julia's ``@warn``
        included) are grouped by kind: at the end, also after a failure,
        a summary is logged, kept in ``self.warnings_summary``
        (:class:`esfex.api.diagnostics.WarningsSummary`) and written to
        ``/diagnostics/warnings`` of the results file. A resumed run adds
        its records to those of the run it resumes.

        A myopic development run writes a checkpoint next to its results
        file after every master year and every dispatched year (see
        :mod:`esfex.io.checkpoint`), so it can be resumed.
        """
        from esfex.api.diagnostics import collect_warnings

        self._hdf5_path = None
        self.warnings_summary = None
        self.resume_plan = None
        with collect_warnings() as collector:
            try:
                if resume_from is not None:
                    if master_only or dispatch_years is not None:
                        raise ValueError("resume_from cannot be combined with master_only "
                                         "or dispatch_years: the resumed run keeps its own")
                    self.resume_plan = self._check_resume(
                        resume_from, years, start_year, force_resume)
                    collector.merge(self.resume_plan.doc.get("warnings"))
                return self._run(years=years, start_year=start_year,
                                 master_only=master_only, dispatch_years=dispatch_years,
                                 keep_arrays=keep_arrays)
            finally:
                self._finish_warnings(collector)

    def _check_resume(self, results, years, start_year, force: bool):
        """The checked :class:`~esfex.io.checkpoint.ResumePlan` of *results*
        (raises ``ResumeError``); a forced difference is logged loudly."""
        from esfex.io.checkpoint import check_resume

        plan = check_resume(results, self.config, self.config_path,
                            years=years, start_year=start_year, force=force,
                            case=self._case_fingerprint)
        for change in plan.forced:
            logger.warning(f"--force-resume: {change}. The years already solved keep the "
                           "results of the case as it was; the rest use the case as it is now.")
        at = (f"at {plan.resume_year}" if plan.resume_year is not None
              else "to finish the file")
        logger.info(f"Resuming {plan.results.name} {at} ({len(plan.master_years)} master "
                    f"and {len(plan.dispatch_years)} dispatch years completed)",
                    extra={"milestone": True})
        return plan

    def _finish_warnings(self, collector) -> None:
        """The run's warnings: summary logged (a milestone, so the basic
        console, which hides warnings, shows it), kept on
        ``self.warnings_summary`` and written to the results file."""
        from esfex.api.diagnostics import write_warnings

        summary = collector.summary()
        self.warnings_summary = summary
        path = getattr(self, "_hdf5_path", None)
        if path is not None and Path(path).exists():
            try:
                write_warnings(path, summary)
            except Exception as exc:  # never fail a run over its diagnostics
                logger.debug(f"Could not write /diagnostics/warnings to {path}: {exc}")
        if summary.total:
            logger.info(f"The run logged {summary.text()}", extra={"milestone": True})

    def _run(
        self,
        years: Optional[int] = None,
        start_year: Optional[int] = None,
        master_only: bool = False,
        dispatch_years: Optional[Iterable[int]] = None,
        keep_arrays: bool = False,
    ) -> list[YearResults]:
        """Body of :meth:`run`."""
        if master_only and self.config.simulation_mode != "development":
            raise ValueError(
                "master_only needs simulation_mode 'development' "
                f"(got {self.config.simulation_mode!r})")
        self.master_solution = None
        self.master_diagnostics = {}
        self._plan_budget_investment = {}
        self._plan_re_share = {}
        self._dispatch_re_share = {}
        reset_run_warnings()
        plan = getattr(self, "resume_plan", None)
        if plan is not None:
            # The resumed run's own horizon and dispatch years
            years = int(plan.doc["run"]["years"])
            start_year = int(plan.doc["run"]["start_year"])
            stored = plan.doc["run"].get("dispatch_years")
            dispatch_years = stored if stored is not None else range(start_year, start_year + years)
        years = years or DEFAULT_RUN_YEARS
        self._start_date = self._resolve_start_date(start_year)
        start_year = self._start_date.year
        end_year = start_year + years
        years_range = list(range(start_year, end_year))

        # Years that run the operational dispatch (None: all of them).
        if dispatch_years is not None:
            ops_only = {int(y) for y in dispatch_years}
        else:
            env_years = os.environ.get("ESFEX_OPS_ONLY_YEARS", "").strip()
            ops_only = ({int(y) for y in env_years.replace(",", " ").split() if y}
                        if env_years else None)
            if ops_only:
                logger.warning(
                    f"[DEBUG] ESFEX_OPS_ONLY_YEARS={sorted(ops_only)} "
                    f"— skipping all other operational years")
        if ops_only is not None:
            unknown = sorted(ops_only - set(years_range))
            if unknown or not ops_only:
                raise ValueError(
                    f"dispatch_years {unknown or '[]'} outside the horizon "
                    f"{years_range[0]}-{years_range[-1]}")

        # unit_commitment mode is a single-shot dispatch over the first
        # ``unit_commitment_hours`` hours of one year; iterating the full
        # planning horizon would repeat the same short window N times.
        # Dispatch one year only: the first horizon year, or the first of
        # ``dispatch_years`` (years before it keep their data blocks).
        # (development mode plans the whole horizon — unchanged.)
        if self.config.simulation_mode == "unit_commitment":
            uc_year = min(ops_only) if ops_only else years_range[0]
            years_range = years_range[:years_range.index(uc_year) + 1]
            ops_only = {uc_year}
            end_year = years_range[-1] + 1
        run_years = [y for y in years_range if ops_only is None or y in ops_only]

        self._set_unit_ages(start_year, years_range)
        self._check_lead_times(years_range)
        if (self.master_system.transmission_interfaces
                and self.config.simulation_mode == "development"
                and self.config.master_problem.solver_method == "benders"):
            raise ValueError("transmission_interfaces: the Benders master does not model them; "
                             "change master_problem.solver_method")
        logger.info(f"Starting simulation: {run_years[0]} to {run_years[-1] + 1}")
        self._log_model_clock()
        self._log_re_shortfall_price()
        start_time = time.time()

        # Plugin hook: pre_simulation
        self._pm.call_hook("pre_simulation", config=self.config, output_dir=self.output_dir)

        # ============================================================
        # LOAD ALL DATA FOR FULL HORIZON
        # ============================================================
        logger.debug("Loading data...")

        # Load base demand for ALL years
        base_demand, total_hours, num_nodes, years_list, time_index = self._load_demand(
            years=years,
            start_year=start_year
        )
        logger.debug(f"Loaded base demand: {total_hours} hours, {num_nodes} nodes")

        # Generate EV demand profiles for ALL years (with S-curve growth)
        ev_demand, ev_charging_profiles, v2g_availability_profiles = self._generate_ev_demand(
            num_nodes=num_nodes,
            total_hours=total_hours,
            base_year=start_year,
            target_year=end_year,
        )

        # Total demand: when EV optimization is enabled, ev_charging in the Julia
        # power balance already handles EV demand, so do NOT add it to base_demand
        # (otherwise EV demand is double-counted: once in demand array, once as ev_charging variable)
        sys = self.primary_system
        ev_optimization_enabled = (
            hasattr(sys, 'ev_categories') and sys.ev_categories
            and ev_charging_profiles is not None
        )
        if ev_optimization_enabled:
            total_demand = base_demand
            logger.debug(
                f"EV optimization enabled: base demand = {np.sum(base_demand):.0f} MWh, "
                f"EV demand handled by optimizer = {np.sum(ev_demand):.0f} MWh"
            )
        elif not ev_demand.any():
            # No EV demand: the total is the base demand, held once
            total_demand = base_demand
        else:
            total_demand = base_demand + ev_demand
            logger.debug(f"Total demand (base + EV): {np.sum(total_demand):.0f} MWh")

        # Plugin hook: post_demand_loaded (plugins may return modified demand)
        demand_overrides = self._pm.call_hook(
            "post_demand_loaded",
            base_demand=base_demand,
            ev_demand=ev_demand,
            total_demand=total_demand,
            config=self.config,
        )
        if demand_overrides:
            total_demand = demand_overrides[-1]
            logger.debug(f"Plugin modified total demand: {np.sum(total_demand):.0f} MWh")

        # Store for later use
        self._base_demand = base_demand
        self._ev_demand = ev_demand
        self._ev_charging_profiles = ev_charging_profiles
        self._v2g_availability_profiles = v2g_availability_profiles
        self._time_index = time_index
        self._total_hours = total_hours

        # Use first year's hours for single-year calculations.
        # In unit_commitment mode the user controls how many hours of the
        # year to dispatch via ``unit_commitment_hours`` — without this
        # cap the UC mode would expand to the full 8760-hour year and
        # ignore the field entirely. Development mode always uses the
        # full year because the master plans 8760 h.
        hours_per_year = min(HOURS_STD_YEAR, total_hours)
        if self.config.simulation_mode == "unit_commitment":
            uc_hours = int(getattr(self.config, "unit_commitment_hours", hours_per_year))
            uc_hours = max(1, min(uc_hours, hours_per_year))
            if uc_hours < hours_per_year:
                logger.info(
                    f"UC mode: capping dispatch horizon to "
                    f"unit_commitment_hours={uc_hours} (was {hours_per_year})"
                )
                hours_per_year = uc_hours
        hours = hours_per_year

        logger.debug(f"Stored demand data: base={np.sum(base_demand):.0f} MWh, "
                    f"EV={np.sum(ev_demand):.0f} MWh, total={np.sum(total_demand):.0f} MWh")

        # Build ordered generator/battery name lists (matching Julia solver index order).
        # _gen_fuels is the parallel fuel list: written to each generation
        # dataset as ``ds.attrs["fuel"]`` so the dashboard can bucket by
        # fuel directly (no name-parsing). The config's ``technology``
        # field is unreliable here (orphan IDs like ``tech_5`` that don't
        # resolve in the ``technologies`` dict), so we rely on fuel only.
        self._gen_names = unique_unit_names([
            gen.name if hasattr(gen, 'name') else key
            for key, gen in self.primary_system.generators.items()
        ])
        self._gen_fuels = [
            (getattr(gen, 'fuel', None) or '') or ''
            for _, gen in self.primary_system.generators.items()
        ]
        # Renewable by the model's rule (type "Renewable"), stamped on each
        # generation dataset as ``attrs["is_renewable"]`` for the RE share
        self._gen_renewable = [
            gen.type == "Renewable" for gen in self.primary_system.generators.values()
        ]
        # Committed in unit commitment (not a variable renewable everywhere):
        # only these get gen_status / gen_startup datasets
        self._gen_committed = [
            is_committed_unit(gen.type, gen.fuel, getattr(gen, 'reservoir_capacity', None))
            for gen in self.primary_system.generators.values()
        ]
        self._bat_names = unique_unit_names([
            bat.name if hasattr(bat, 'name') else key
            for key, bat in self.primary_system.batteries.items()
        ])
        # MW in service per unit, set each year (see _rebuild_unit_names)
        self._gen_in_service_mw = []
        self._gen_num_units = []
        self._bat_in_service_mw = []

        # Preload all availability profiles ONCE (cache for operational phase)
        self._availability_cache = self._preload_availability_profiles(num_nodes)
        logger.debug(f"Preloaded {len(self._availability_cache)} availability profiles")
        self._inflow_cache = self._preload_inflow_profiles(num_nodes)
        self._num_nodes = num_nodes

        # Build bus-to-node mapping for aggregating bus-level results to
        # node-level. Needed whenever the bus list is not the identity mapping
        # over nodes — including the FEWER-buses-than-nodes case a reduced
        # network produces, which the old ``len(buses) > num_nodes`` test
        # missed, leaving bus-indexed results exported as if node-indexed
        # (the Result Viewer then read 289 buses as 289 hours ≈ 13 days).
        from esfex.bridge.converters import node_bus_mapping_required
        sys_cfg = self.primary_system
        if sys_cfg.buses and node_bus_mapping_required(sys_cfg.buses, num_nodes):
            self._bus_to_node = [bus.parent_node for bus in sys_cfg.buses]
            self._num_buses = len(sys_cfg.buses)
        else:
            self._bus_to_node = None
            self._num_buses = num_nodes

        # ── Zone expansion: add virtual nodes for development zones ──
        self._zone_mappings = []
        if self.primary_system.development_zones:
            expanded_sys, self._zone_mappings = expand_config_with_zones(
                self.primary_system,
            )
            if self.master_system is self.primary_system:
                self.master_system = expanded_sys
            else:
                # The master network is node-level (one bus per node), so a
                # zone's target bus becomes that bus's node there. Zones get
                # the same virtual node indices in both networks.
                op_buses = self.primary_system.buses or []
                master_zones = [
                    z.model_copy(update={"target_bus": (
                        op_buses[z.target_bus].parent_node
                        if z.target_bus is not None and z.target_bus < len(op_buses)
                        else None)})
                    for z in self.primary_system.development_zones
                ]
                self.master_system, _ = expand_config_with_zones(
                    self.master_system.model_copy(
                        update={"development_zones": master_zones}),
                )
            self.primary_system = expanded_sys

            num_zone_nodes = len(self._zone_mappings)
            old_num_nodes = num_nodes
            num_nodes = expanded_sys.nodes.num_nodes
            self._num_nodes = num_nodes

            # The zone buses join the bus list: refresh the bus → node map.
            if expanded_sys.buses and node_bus_mapping_required(expanded_sys.buses, num_nodes):
                self._bus_to_node = [bus.parent_node for bus in expanded_sys.buses]
                self._num_buses = len(expanded_sys.buses)
            else:
                self._bus_to_node = None
                self._num_buses = num_nodes

            # The zone nodes have no demand. The total stays the base
            # demand's own array where it was.
            total_is_base = total_demand is base_demand
            base_demand = demand_with_nodes(base_demand, num_zone_nodes)
            total_demand = (base_demand if total_is_base
                            else demand_with_nodes(total_demand, num_zone_nodes))
            ev_demand = demand_with_nodes(ev_demand, num_zone_nodes)
            self._base_demand = base_demand
            self._ev_demand = ev_demand

            # Each zone node takes the availability of its nearest bus's
            # parent node. The reservoir inflows get the zone columns too (a
            # zone node has no reservoir, so nothing reads them): a cache
            # narrower than the nodes made the master read the files again,
            # without placing each system's columns at its own nodes.
            ref_nodes = [m.nearest_bus_parent_node for m in self._zone_mappings]
            self._availability_cache = _profiles_with_zone_nodes(
                self._availability_cache, old_num_nodes, ref_nodes)
            self._inflow_cache = _profiles_with_zone_nodes(
                self._inflow_cache, old_num_nodes, ref_nodes)

            logger.debug(
                f"Zone expansion: {old_num_nodes} → {num_nodes} nodes "
                f"({num_zone_nodes} zones: "
                f"{', '.join(m.zone_name for m in self._zone_mappings)})"
            )

        # Each sector's share of the demand at each node (zone nodes
        # included): a window's sectoral demand is its demand times the share
        self._sector_shares = self._create_sector_shares(num_nodes)

        # ── Rooftop solar generation ──
        self._rooftop_generation = None  # (total_hours × num_nodes) or None
        if self.primary_system.sim_rooftop and self.primary_system.rooftop_solar_config:
            self._rooftop_generation = self._generate_rooftop_solar(
                num_nodes=num_nodes,
                total_hours=total_hours,
                years_range=years_range,
                start_year=start_year,
            )
            if self._rooftop_generation is not None:
                logger.debug(
                    f"Rooftop solar: peak={np.max(np.sum(self._rooftop_generation, axis=1)):.1f} MW, "
                    f"total={np.sum(self._rooftop_generation):.0f} MWh"
                )

        # Initialize units configuration
        units_config = self._gather_units()

        # Initialize simulation state
        self.state = SimulationState(
            year=start_year,
            base_year=start_year,
            units_config=units_config,
        )

        # Initialize HDF5 output file
        # Build results filename: <config_stem>_<ddmmyyyy>_<HHMM>.h5
        if plan is not None:
            # A resumed run appends to its own file, without what the
            # interrupted run wrote of the year it did not finish
            from esfex.io.checkpoint import truncate_results

            hdf5_path = plan.results
            dropped = truncate_results(hdf5_path, set(plan.dispatch_years))
            if dropped:
                logger.info(f"Dropped the unfinished year(s) {dropped} from {hdf5_path.name}")
        else:
            _cfg_stem = self.config_path.stem if self.config_path else self.system_name
            _now = datetime.now()
            _ts = _now.strftime("%d%m%Y_%H%M")
            hdf5_path = self.output_dir / f"{_cfg_stem}_{_ts}.h5"
        # Stash on self so deeper methods (MGA export inside the master
        # problem solver) can reach the same file without threading the
        # path through several function signatures.
        self._hdf5_path = hdf5_path
        if plan is None:
            self._initialize_hdf5(
                hdf5_path,
                num_nodes=num_nodes,
                # Years actually dispatched (unit_commitment runs only one)
                num_years=len(run_years),
                start_year=run_years[0],
                end_year=run_years[-1] + 1,
            )
        self._start_checkpoints(hdf5_path, master_only, years_range, ops_only)

        # ============================================================
        # STEP 1: SOLVE MASTER PROBLEM (only in development mode)
        # ============================================================
        master_investments = {}
        master_retirements = {}
        master_cumulative_caps = {}
        master_re_targets = {}

        resume_dispatch = plan is not None and plan.phase == PHASE_DISPATCH

        if self.config.simulation_mode == "development" and resume_dispatch:
            # Every master year was solved before the interruption
            (master_investments, master_retirements, master_cumulative_caps,
             master_re_targets) = self._restore_master_plan(plan.state)
            logger.info(f"Master plan of {len(master_investments)} years restored from "
                        f"{plan.checkpoint.name}")
            self._pm.call_hook(
                "post_master_problem",
                investments=master_investments,
                retirements=master_retirements,
                config=self.config,
            )
        elif self.config.simulation_mode == "development":
            _warn_adequacy_off(self.config.systems, self.config.master_problem)
            logger.info("Step 1: Solving Master Investment Problem for ALL years")
            self._pm.call_hook("pre_master_problem", config=self.config, years=years_range)

            with console.status("[bold blue]Solving Master Problem...[/bold blue]") as status:
                # The master has no EV model: it plans with base + EV charging
                # demand. (With EV optimization total_demand leaves EV out,
                # since the dispatch serves it through ev_charging.)
                master_total = total_demand + ev_demand if ev_optimization_enabled else total_demand

                try:
                    master_result = self._solve_master_problem(
                        years_range=years_range,
                        # First year as reference for demand growth calculation
                        demand=self._extract_year_demand(master_total, 0, hours_per_year),
                        hours=hours_per_year,
                        num_nodes=num_nodes,
                        ev_demand=ev_demand,
                        total_demand=master_total,
                    )
                except RunAbortedError:
                    # e.g. MGA found none of the alternatives asked for
                    self._pm.teardown_all()
                    raise
                # With EVs it is an array of its own, which the dispatch
                # does not read
                del master_total
                if master_result is None or master_result[0] is None:
                    master_investments = None
                    master_re_targets = {}
                else:
                    master_investments, master_retirements, master_cumulative_caps, master_re_targets = master_result

            if master_investments is None:
                logger.error("Master problem failed. Aborting simulation.")
                # What the years solved before the failure bound
                self._write_master_diagnostics(hdf5_path)
                self._pm.teardown_all()
                raise RunAbortedError(
                    "the master problem found no plan (see the log above); "
                    "no operational dispatch was run")

            total_inv = sum(len(v) for v in master_investments.values())
            total_ret = sum(len(v) for v in master_retirements.values())
            console.print(f"[green]Master Problem solved[/green] ({total_inv} investments, {total_ret} retirements)")
            logger.info(f"Master problem solved for {len(years_range)} years")

            self._write_npv_retirements(hdf5_path)
            self._write_master_diagnostics(hdf5_path)
            self._write_master_operation(hdf5_path)
            self._master_plan = (master_investments, master_retirements,
                                 master_cumulative_caps, master_re_targets)
            self._write_checkpoint(PHASE_DISPATCH, run_years[0])
            self._pm.call_hook(
                "post_master_problem",
                investments=master_investments,
                retirements=master_retirements,
                config=self.config,
            )
            if master_only:
                self.master_solution = {
                    "investments": master_investments,
                    "retirements": master_retirements,
                    "cumulative_capacities": master_cumulative_caps,
                    "re_targets": master_re_targets,
                    # Its operation on the days it models
                    # (esfex.io.master_operation); empty under Benders and MGA
                    "operation": self._master_operation,
                }
                self._finalize_hdf5(hdf5_path)
                self._pm.teardown_all()
                return []
        else:
            logger.info(
                f"{self.config.simulation_mode} mode: skipping Master Problem")

        # ============================================================
        # STEP 2: RUN OPERATIONAL SUBPROBLEMS YEAR BY YEAR
        # ============================================================
        logger.info("Step 2: Running operational subproblems year by year")

        cumulative_units_config = deepcopy(units_config)
        num_years = len(years_range)

        # When stdout is a pipe (not a terminal) the consumer is most
        # likely the GUI subprocess in python_console.py. Rich's Live
        # renders thousands of progress frames; a final flush on
        # `__exit__` can overflow the pipe buffer (BlockingIOError on
        # fds left in O_NONBLOCK by juliacall). `transient=True` tells
        # Rich to clear the live region on exit, which is both nicer
        # for the GUI console and avoids the heavy final paint.
        import sys as _sys
        _is_tty = False
        try:
            _is_tty = bool(_sys.stdout.isatty())
        except (AttributeError, OSError, ValueError):
            pass
        with Progress(
            SpinnerColumn("line"),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            TimeRemainingColumn(),
            console=console,
            transient=not _is_tty,
        ) as progress:
            self._progress = progress
            year_task = progress.add_task(
                f"[cyan]Operational Dispatch[/cyan]",
                total=len(run_years)
            )
            window_task = progress.add_task(
                "[dim]Windows[/dim]", total=1, visible=False
            )

            # Years an interrupted run dispatched (resumed run): their
            # results are in the file; the carry-over is where they ended
            done = set(plan.dispatch_years) if resume_dispatch else set()
            if done:
                self._restore_dispatch_state(plan.state)
                progress.update(year_task, advance=len(done & set(run_years)))
            for year_idx, year in enumerate(years_range):
                if (ops_only is not None and year not in ops_only) or year in done:
                    # The master's builds are per-year increments: a
                    # skipped year's must still reach the later years.
                    self._apply_master_builds(master_investments.get(year, {}))
                    continue
                logger.debug(f"Year {year} ({year_idx+1}/{num_years})")
                self.state.year = year

                # Update progress description
                progress.update(year_task, description=f"[cyan]Year {year}[/cyan] ({year_idx+1}/{num_years})")

                try:
                    # Get this year's investment decisions from MasterProblem
                    year_investments = master_investments.get(year, {})

                    # Apply transmission investments to network adjacency matrix
                    self._apply_master_builds(year_investments)

                    # Build cumulative_units_config from MasterProblem's cumulative
                    # capacities. This correctly handles:
                    # - Existing units: age-based retirement + degradation
                    # - Investments: each with its own age tracking (NOT retired
                    #   when the original unit retires)
                    year_caps = master_cumulative_caps.get(year, {})
                    if year_caps:
                        cumulative_units_config = self._build_config_from_cumulative(
                            units_config, year_caps, year_offset=year_idx
                        )
                        self._apply_npv_retirements(cumulative_units_config, year)

                    # Rebuild gen/bat name lists to include virtual units
                    # (must happen BEFORE HDF5 export so all generators are captured)
                    self._rebuild_unit_names(cumulative_units_config,
                                             year_offset=year - self.state.base_year)

                    # Log capacity state for debugging
                    cap_summary = []
                    for ukey, udata in cumulative_units_config.items():
                        name = udata.get("name", ukey)
                        if udata.get("_type") == "battery" or udata.get("type") == "Storage":
                            # Battery: show power and energy capacity
                            charge_pow = udata.get("MaxChargePower", [])
                            cap_mwh = udata.get("capacity", [])
                            total_pow = sum(charge_pow) if charge_pow else 0
                            total_cap = sum(cap_mwh) if cap_mwh else 0
                            if total_pow > 0.01 or total_cap > 0.01:
                                cap_summary.append(f"{name}={total_pow:.1f}MW/{total_cap:.1f}MWh")
                        else:
                            rp = udata.get("rated_power", [])
                            total = sum(rp) if rp else 0
                            if total > 0.01:
                                cap_summary.append(f"{name}={total:.1f}MW")
                    logger.debug(f"Year {year} capacity: {', '.join(cap_summary)}")
                    if year_investments:
                        logger.debug(f"  Investments: {year_investments}")

                    # Extract year demand from total_demand (base + EV)
                    y_idx = year - start_year
                    year_demand = self._extract_year_demand(
                        total_demand, y_idx, hours_per_year
                    )
                    logger.debug(f"Year {year} demand: {np.sum(year_demand):.0f} MWh "
                                f"(peak: {np.max(np.sum(year_demand, axis=1)):.0f} MW)")

                    # Plugin hook: pre_year
                    self._pm.call_hook(
                        "pre_year",
                        year=year,
                        year_idx=year_idx,
                        units_config=cumulative_units_config,
                        config=self.config,
                    )

                    # Store current units config for derived metrics computation
                    self._current_units_config = cumulative_units_config
                    # and what its investments cost a year, for the LCOE
                    self._unit_annuities = self._investment_annuities(
                        {y: b for y, b in master_investments.items() if y <= year}, year)

                    # Log virtual unit capacities (investment technologies) at INFO level
                    vgen_info = []
                    vbat_info = []
                    for ukey, udata in cumulative_units_config.items():
                        if ukey.startswith("inv_"):
                            name = udata.get("name", ukey)
                            if udata.get("_type") == "battery" or udata.get("type") == "Storage":
                                pow_sum = sum(udata.get("MaxChargePower", []))
                                cap_sum = sum(udata.get("capacity", []))
                                if pow_sum > 0.1 or cap_sum > 0.1:
                                    vbat_info.append(f"{name}={pow_sum:.0f}MW/{cap_sum:.0f}MWh")
                            else:
                                rp_sum = sum(udata.get("rated_power", []))
                                if rp_sum > 0.1:
                                    vgen_info.append(f"{name}={rp_sum:.0f}MW")
                    if vgen_info or vbat_info:
                        logger.info(f"Year {year} investments: {', '.join(vgen_info + vbat_info)}")

                    # Run operational dispatch with rolling horizon.
                    # target_re_penetration is a planning target: the dispatch
                    # gets the master's trajectory value for this year, and
                    # none in the operations modes (no master).
                    # A merged multi-system run has a target per system, as
                    # its master (dispatch_re_targets).
                    plan_targets = master_re_targets.get(year, 0.0)
                    systems = self._dispatch_system_nodes(year, num_nodes)
                    # The growth cap of each system's renewable share
                    # (max_annual_increment), as the master's, measured
                    # from the dispatch of the year before
                    re_caps = self._dispatch_re_caps(year, systems)
                    cap_of = {cap.system: cap for cap in re_caps}
                    per_system = isinstance(plan_targets, (list, tuple))
                    if per_system and len(plan_targets) != len(systems):
                        raise ValueError(
                            f"Year {year}: the master plan has {len(plan_targets)} RE "
                            f"targets for the {len(systems)} systems of the dispatch")
                    if not per_system:
                        systems = [("", None)]
                        plan_targets = [plan_targets]

                    # Cap at what the fixed plan can physically deliver. The
                    # master's target is an aspirational ramp the least-cost
                    # plan does not meet until fossil retires; the operational
                    # cannot build capacity, so an un-capped target only creates
                    # a phantom fre_penetration slack (see _estimate_achievable_re).
                    system_targets = []
                    for (sname, nodes), target in zip(systems, plan_targets):
                        label = f"Year {year} RE target" + (f" of {sname}" if sname else "")
                        if target > 0:
                            achievable_re = self._estimate_achievable_re(
                                cumulative_units_config, year_demand, year_idx=y_idx,
                                nodes=nodes)
                            capped = min(target, achievable_re)
                            if capped < target - 1e-4:
                                logger.info(
                                    f"{label} capped: master={target:.1%} "
                                    f"→ achievable={achievable_re:.1%} (plan capacity-limited)"
                                )
                            target = capped
                            # Nor above the growth cap: a target the cap
                            # keeps out of reach would only be paid as a
                            # shortfall
                            cap = cap_of.get(sname) if per_system else (
                                re_caps[0] if len(re_caps) == 1 else None)
                            if cap is not None and cap.share < target - 1e-4:
                                logger.info(
                                    f"{label} capped: {target:.1%} → {cap.share:.1%} "
                                    "(growth cap of the renewable share, max_annual_increment)")
                                target = cap.share
                        if self.config.simulation_mode == "development":
                            logger.info(f"{label} (operational): {target:.1%}")
                        system_targets.append(float(target))
                    if per_system:
                        year_re_target = system_targets
                        # For the results: the share of the network's
                        # generation the systems' targets ask for together,
                        # each weighted by its demand
                        reported_re_target = _demand_weighted_mean(
                            system_targets, [nodes for _, nodes in systems], year_demand)
                    else:
                        year_re_target = reported_re_target = system_targets[0]
                    year_result = self._run_operational_dispatch(
                        year=year,
                        year_idx=year_idx,
                        num_years=num_years,
                        demand=year_demand,
                        hours=len(year_demand),
                        num_nodes=num_nodes,
                        units_config=cumulative_units_config,
                        re_penetration_target=year_re_target,
                        re_caps=re_caps,
                    )
                    if year_result.re_growth_cap:
                        self._dispatch_re_share[year] = {
                            sname: cap["share"]
                            for sname, cap in year_result.re_growth_cap.items()}
                    year_result.investments = year_investments
                    year_result.retirements = master_retirements.get(year, {})
                    year_result.master_re_target = reported_re_target
                    if per_system:
                        year_result.master_re_target_by_system = {
                            sname: target for (sname, _), target in zip(systems, system_targets)}
                    year_result.master_line_losses = self._master_line_losses.get(year)
                    year_result.results_file = str(hdf5_path)

                    self.results.append(year_result)

                    # Export year results to HDF5
                    self._append_year_to_hdf5(hdf5_path, year_result)

                    # Plugin hook: post_year (HDF5 opened in append mode)
                    try:
                        import h5py
                        with h5py.File(hdf5_path, "a") as h5f:
                            self._pm.call_hook(
                                "post_year",
                                year=year,
                                result=year_result,
                                hdf5_file=h5f,
                                output_dir=self.output_dir,
                                config=self.config,
                            )
                    except ImportError:
                        self._pm.call_hook(
                            "post_year",
                            year=year,
                            result=year_result,
                            hdf5_file=None,
                            output_dir=self.output_dir,
                            config=self.config,
                        )

                    nxt = [y for y in run_years if y > year]
                    self._write_checkpoint(PHASE_DISPATCH, nxt[0] if nxt else None,
                                           completed=year_result)
                    logger.info(f"Year {year} completed: objective=${year_result.objective:,.0f}")
                    logger.info(
                        f"  → RE={year_result.re_penetration:.1%} | "
                        f"cost=${year_result.objective:,.0f} | "
                        f"gen={year_result.total_generation:,.0f}MWh | "
                        f"shed={year_result.load_shed:.1f}MWh"
                    )
                    # The year is in the results file and nothing in the run
                    # reads it again: only its totals and decisions stay
                    if not keep_arrays:
                        year_result.release_arrays()
                except Exception as e:
                    logger.error(f"Year {year} failed: {e}", exc_info=True)
                    progress.stop()
                    raise

                # Update progress
                progress.update(year_task, advance=1)

                # Clean up memory
                gc.collect()

            self._progress = None

        # Finalize HDF5 file
        self._finalize_hdf5(hdf5_path)
        self._write_checkpoint(PHASE_COMPLETE, None)

        # Plugin hook: post_simulation
        self._pm.call_hook(
            "post_simulation",
            results=self.results,
            hdf5_path=hdf5_path,
            output_dir=self.output_dir,
            config=self.config,
        )

        # Teardown plugins
        self._pm.teardown_all()

        total_time = time.time() - start_time
        console.print(f"\n[bold green]Simulation completed[/bold green] in {total_time/60:.1f} minutes")
        console.print(f"[bold]Results exported to:[/bold] {hdf5_path}")
        logger.info(f"Simulation completed in {total_time/60:.1f} minutes")

        return self.results

    def _log_model_clock(self) -> None:
        """Log the clock the case's hourly series are on (a warning when the
        case does not record one), and the node time zones when there are
        several."""
        from esfex.utils.model_clock import log_case_clock

        coords: list[tuple[float, float]] = []
        for name in self._system_names:
            nc = getattr(self.config.systems[name].nodes, "node_coordinates", None)
            coords.extend((c.latitude, c.longitude) for c in nc or [])
        try:
            log_case_clock(self.config.temporal.model_clock, coords)
        except Exception as exc:  # never block a run on a log line
            logger.debug(f"Model clock log failed: {exc}")

    def _log_re_shortfall_price(self) -> None:
        """Say once per run that a shortfall of the RE target is priced at
        the default: ``penalties.fre_penetration_loss`` of 0 or less means
        the default, in the master and in every dispatch window (the dispatch
        warned at each window, as "not configured")."""
        if self.config.simulation_mode != "development":
            return  # no RE target without a master
        system = self.primary_system
        targets = [max(s.target_re_penetration_by_year.values(),
                       default=s.target_re_penetration or 0.0)
                   for s in ([self.config.systems[n] for n in self._system_node_offsets]
                             if len(self._system_node_offsets) > 1 else [system])]
        if max(targets) <= 0:
            return
        prices = ([s.penalties.fre_penetration_loss for s in system.merged_systems]
                  or [system.penalties.fre_penetration_loss])
        price = min(p for p, target in zip(prices, targets) if target > 0)
        if price <= 0:
            logger.warning(
                f"penalties.fre_penetration_loss is {price:g}: a MWh missing from the RE "
                f"target costs the default, {DEFAULT_RE_SHORTFALL_PRICE:g} $/MWh, in the "
                "master and in the dispatch")

    def _set_unit_ages(self, start_year: int, years_range: list[int]) -> None:
        """Turn each existing unit's ``in_service_year`` into its age in the
        run's first year (:func:`unit_ages`), negative for a unit that enters
        service later: the master, the dispatch and the reports read only the
        age. Logs the units that enter within the horizon or after it."""
        from esfex.config.schema import unit_ages

        for sysc in [*self.config.systems.values(), self.master_system, self.primary_system]:
            for unit in [*sysc.generators.values(), *sysc.batteries.values()]:
                unit.initial_age = unit_ages(unit, start_year)

        sysc = self.primary_system
        entering: dict[int, float] = {}
        n_units = 0
        for units, power_key in ((sysc.generators, "rated_power"),
                                 (sysc.batteries, "MaxDischargePower")):
            for unit in units.values():
                power = _per_node_list(getattr(unit, power_key) or [], sysc.num_nodes)
                ages = _per_node_list(unit.initial_age, sysc.num_nodes, 0)
                coming = [(start_year - int(a), float(p))
                          for a, p in zip(ages, power) if a < 0 and p > 0]
                n_units += bool(coming)
                for year, mw in coming:
                    entering[year] = entering.get(year, 0.0) + mw
        if not entering:
            return
        if (self.config.simulation_mode == "development"
                and getattr(self.config.master_problem, "solver_method", None) == "benders"):
            raise ValueError(
                "in_service_year: the Benders master does not model units that enter service "
                "after the first year; use master_problem.solver_method: monolithic")
        within = {y: mw for y, mw in sorted(entering.items()) if y <= years_range[-1]}
        later = sum(mw for y, mw in entering.items() if y > years_range[-1])
        text = ", ".join(f"{mw:,.0f} MW in {y}" for y, mw in within.items())
        if later:
            text += (", " if text else "") + f"{later:,.0f} MW after the horizon"
        logger.info(f"Units under construction: {n_units} existing unit(s) enter service "
                    f"later than {start_year}: {text}")

    def _construction_times(self) -> list[tuple[str, int]]:
        """What the master can build that takes years to build (Julia's
        ``construction_times``), with its ``lead_time``; the lines are
        counted by nodes, one entry per construction time."""
        sysc = self.master_system
        out = [(t.name, t.lead_time)
               for t in [*sysc.technologies.values(), *sysc.battery_technologies.values()]]
        nodes = sysc.nodes
        lines: dict[int, int] = {}
        for room, lead in zip(nodes.transference_invest_max, nodes.transference_lead_time):
            # A development zone's connection may start at any node
            if room > 0 or sysc.development_zones:
                lines[lead] = lines.get(lead, 0) + 1
        out += [(f"lines of {n} node(s)", lead) for lead, n in sorted(lines.items())]
        names = nodes.node_names or []
        out += [("link " + "-".join(names[k] if k < len(names) else str(k) for k in pair), lead)
                for pair, (_, room, lead) in nodes._corridor_invest.items() if room > 0]
        out += [(c.name, c.lead_time)
                for c in [*(sysc.acdc_converters or []), *(sysc.freq_converters or [])]
                if c.invest_max_power > 0]
        out += [(f"reservoir of {g.name}", g.reservoir_lead_time)
                for g in sysc.generators.values() if any(m > 0 for m in g.reservoir_invest_max)]
        if self._pe_enabled(sysc):
            from esfex.utils.fuel_infrastructure import fuel_infrastructure_by_fuel
            out += [(f"electrolyzer {e.name}", e.lead_time)
                    for e in (sysc.electrolyzers or {}).values()
                    if any(m > 0 for m in e.invest_max_power)]
            by_fuel = fuel_infrastructure_by_fuel(
                sysc.fuel_infrastructure.model_dump(), sysc.num_nodes,
                sysc.fuel_transport_routes or [])
            for what, kind in (("storage", "storage"), ("routes", "transport")):
                out += [(f"{what} of {fuel}", lead) for fuel, e in by_fuel.items()
                        for lead in sorted({p["lead_time"] for p in e[kind] if p["room"] > 0})]
        return [(name, lead) for name, lead in out if lead > 0]

    def _check_lead_times(self, years_range: list[int]) -> None:
        """Log from which year each candidate with a ``lead_time`` can enter
        service (Julia's ``build_starts``), with a warning for one that cannot
        within the horizon. The Benders master does not model construction
        times: an error."""
        if self.config.simulation_mode != "development":
            return
        slow = self._construction_times()
        if not slow:
            return
        master_cfg = self.config.master_problem
        if getattr(master_cfg, "solver_method", None) == "benders":
            raise ValueError(
                "lead_time: the Benders master does not model construction times "
                f"({', '.join(name for name, _ in slow)}); set lead_time to 0 or change "
                "master_problem.solver_method")
        # Builds enter service at the investment-period starts; every year of
        # a myopic run is one
        period = (1 if getattr(master_cfg, "planning_mode", None) == "myopic" else
                  max(1, int(self.config.temporal.investment_resolution) // HOURS_STD_YEAR))
        first = [years_range[0] + -(-lead // period) * period for _, lead in slow]
        logger.info("Construction times: " + ", ".join(
            f"{name} {lead} year(s), in service from {year}"
            for (name, lead), year in zip(slow, first)))
        never = [name for (name, _), year in zip(slow, first) if year > years_range[-1]]
        if never:
            logger.warning(
                f"lead_time: {', '.join(never)} cannot enter service by {years_range[-1]}, "
                "the last year of the run: the master builds none")

    def _resolve_start_date(self, start_year: Optional[int] = None) -> datetime:
        """Timestamp of hour 0: ``date_start``, moved to ``start_year`` if given."""
        start = parse_date_start(getattr(self.config, 'date_start', "01/01/2025 00:00"))
        if start_year is None or start_year == start.year:
            return start
        try:
            return start.replace(year=int(start_year))
        except ValueError:  # 29 Feb in a common year
            return start.replace(year=int(start_year), month=3, day=1)

    def _data_start(self) -> datetime:
        """Timestamp of the first data row: ``date_start``.

        This is the data's own calendar, which decides the Feb 29 rows that
        are dropped; ``run(start_year=...)`` only relabels the years and
        never changes it.
        """
        return self._resolve_start_date()

    def _load_demand(
        self,
        years: int,
        start_year: int
    ) -> Tuple[np.ndarray, int, int, List[int], List[datetime]]:
        """Load demand data from all configured systems and concatenate.

        For multi-system configs each system's demand is loaded separately
        and horizontally stacked so that columns align with the merged
        node numbering (system A nodes first, then system B, …).

        Returns:
            Tuple of (demand_array, total_hours, num_nodes, years_list, time_index)
        """
        hours_per_year = HOURS_STD_YEAR
        total_hours_needed = years * hours_per_year
        years_list = list(range(start_year, start_year + years))

        # Demand files resolve relative to the config directory first (so a
        # portable project — config + demand/ next to it — runs from anywhere),
        # falling back to the path as-given (CWD-relative or absolute) for
        # backward compatibility with existing configs.
        config_dir = Path(self.config_path).parent if self.config_path else Path('.')

        def _resolve_demand(p) -> Path:
            fp = Path(p)
            if not fp.is_absolute():
                cand = config_dir / fp
                if cand.exists():
                    return cand
            return fp

        # Hour 0 is the first data row; labels start at the (possibly
        # relabelled) start date and skip Feb 29 (every model year is 8760 h).
        # The Feb 29 rows dropped are those of the data's calendar.
        start_date = self._data_start()
        label_start = getattr(self, '_start_date', None) or start_date
        time_index = list(model_time_index(label_start, total_hours_needed).to_pydatetime())

        # Load demand per system and concatenate
        demand_parts: list[np.ndarray] = []
        for sname in self._system_names:
            sys = self.config.systems[sname]
            import math
            expected_nodes = sys.nodes.num_nodes or int(math.sqrt(len(sys.nodes.nodes_connections)))

            # Determine file list: prefer demand_paths (per-node), fall back to demand_path
            if sys.demand_paths:
                file_list = [_resolve_demand(p) for p in sys.demand_paths]
                if len(file_list) != expected_nodes:
                    raise ValueError(
                        f"System '{sname}': demand_paths has {len(file_list)} entries "
                        f"but system has {expected_nodes} nodes"
                    )
            elif sys.demand_path:
                dp = _resolve_demand(sys.demand_path)
                # Single file — check if it's a multi-column file or a single-node file
                test_df = _read_tabular(dp, nrows=2)
                if test_df.shape[1] >= expected_nodes:
                    # Multi-column file covers all nodes
                    file_list = [dp]
                else:
                    # Single-column file — auto-discover per-node siblings
                    import re
                    m = re.search(r'(demand_node_)\d+', dp.stem)
                    if m:
                        prefix = m.group(1)
                        file_list = [dp.parent / f"{prefix}{ni}{dp.suffix}" for ni in range(expected_nodes)]
                    else:
                        file_list = [dp]
            else:
                raise ValueError(f"No demand_path or demand_paths configured for system '{sname}'")

            try:
                if len(file_list) == 1 and not (sys.demand_paths and expected_nodes > 1):
                    # Single file (possibly multi-column)
                    fp = file_list[0]
                    if not fp.exists():
                        raise FileNotFoundError(f"Demand file not found: {fp}")
                    raw = read_hourly_table(fp)
                else:
                    # Multiple per-node files — load and hstack
                    for ni, fp in enumerate(file_list):
                        if not fp.exists():
                            raise FileNotFoundError(
                                f"Per-node demand file missing for '{sname}' node {ni}: {fp}"
                            )
                    # Several at once: pandas parses a file without holding
                    # Python's lock
                    with ThreadPoolExecutor(max_workers=8) as pool:
                        node_arrays = [arr[:, :1]  # take first column only
                                       for arr in pool.map(read_hourly_table, file_list)]
                    min_h = min(a.shape[0] for a in node_arrays)
                    raw = np.hstack([a[:min_h] for a in node_arrays])

                # Model years are 8760 h: drop Feb 29 rows of leap-year data.
                n_read = raw.shape[0]
                raw = drop_leap_days(raw, start_date)
                if raw.shape[0] != n_read:
                    logger.info(
                        f"Demand for '{sname}': dropped {n_read - raw.shape[0]} "
                        f"Feb 29 hours (every model year is {HOURS_STD_YEAR} h)"
                    )
                file_hours = raw.shape[0]
                file_nodes = raw.shape[1]
                logger.debug(f"Read demand for '{sname}': {file_hours}h × {file_nodes} nodes")
            except (FileNotFoundError, ValueError):
                raise
            except Exception as e:
                raise IOError(f"Failed to load demand for '{sname}': {e}")

            # Tile / trim to match horizon
            if file_hours >= total_hours_needed:
                part = raw[:total_hours_needed, :]
            elif file_hours >= hours_per_year:
                first_year = raw[:hours_per_year, :]
                part = np.tile(first_year, (years, 1))
                logger.warning(f"Demand for '{sname}' has {file_hours}h — tiling first year for {years} years.")
            else:
                part = raw
                logger.warning(f"Demand for '{sname}' has only {file_hours}h (< 1 year).")

            # Apply per-system demand scale
            part = part * sys.demand_scale
            demand_parts.append(part)

        # Ensure all parts have same number of rows
        min_rows = min(p.shape[0] for p in demand_parts)
        demand_parts = [p[:min_rows, :] for p in demand_parts]
        if min_rows < total_hours_needed:
            time_index = time_index[:min_rows]

        demand = np.hstack(demand_parts)
        total_hours = demand.shape[0]
        num_nodes = demand.shape[1]

        logger.debug(
            f"Total demand loaded: {np.sum(demand):.0f} MWh ({np.sum(demand)/1e6:.2f} TWh), "
            f"hours={total_hours}, nodes={num_nodes} "
            f"({' + '.join(f'{p.shape[1]}' for p in demand_parts)} merged)"
        )
        logger.debug(f"Years: {years_list[0]} to {years_list[-1]}")

        return demand, total_hours, num_nodes, years_list, time_index

    def _generate_ev_demand(
        self,
        num_nodes: int,
        total_hours: int,
        base_year: int,
        target_year: int,
    ) -> Tuple[np.ndarray, pd.DataFrame, pd.DataFrame]:
        """Generate EV charging demand with S-curve fleet growth.

        Args:
            num_nodes: Number of nodes in the system
            total_hours: Total simulation hours
            base_year: Base year for growth calculations
            target_year: Target year for projections

        Returns:
            Tuple of (ev_demand_array, ev_charging_profiles, v2g_availability_profiles)
            ev_demand_array has shape (total_hours, num_nodes)
        """
        sys = self.primary_system

        # Check if EV configuration exists
        if not sys.ev_categories or not sys.ev_quantity or not sys.base_patterns:
            logger.debug("No EV configuration found. Skipping EV demand generation.")
            return zero_demand(total_hours, num_nodes), None, None

        # Convert Pydantic models to dicts for the generate functions
        ev_categories_dict = {
            name: cat.model_dump() for name, cat in sys.ev_categories.items()
        }
        # _build_ev_config sizes the dispatch fleet on the same S-curve.
        self._ev_years = (base_year, target_year)

        logger.debug(f"Generating EV profiles for {total_hours} hours, {num_nodes} nodes")
        logger.debug(f"EV categories: {list(ev_categories_dict.keys())}")
        logger.debug(f"Base year: {base_year}, Target year: {target_year}")

        # Generate EV charging profiles (includes S-curve growth)
        ev_charging = generate_ev_profiles(
            num_nodes=num_nodes,
            num_hours=total_hours,
            ev_categories=ev_categories_dict,
            ev_quantity=sys.ev_quantity,
            base_patterns=sys.base_patterns,
            base_year=base_year,
            target_year=target_year,
        )

        # Generate V2G availability profiles (includes S-curve growth)
        v2g_availability = generate_v2g_availability(
            num_nodes=num_nodes,
            num_hours=total_hours,
            ev_categories=ev_categories_dict,
            ev_quantity=sys.ev_quantity,
            base_patterns=sys.base_patterns,
            base_year=base_year,
            target_year=target_year,
        )

        # Aggregate EV profiles to get total demand per node
        ev_demand = aggregate_ev_profiles(ev_charging, num_nodes)

        # Log EV demand statistics
        hours_per_year = HOURS_STD_YEAR
        first_year_demand = ev_demand[:hours_per_year, :]
        last_year_start = max(0, total_hours - hours_per_year)
        last_year_demand = ev_demand[last_year_start:, :]

        first_year_peak = np.max(np.sum(first_year_demand, axis=1))
        last_year_peak = np.max(np.sum(last_year_demand, axis=1)) if len(last_year_demand) > 0 else 0

        logger.debug(f"EV demand generated: first year peak = {first_year_peak:.1f} MW, "
                    f"last year peak = {last_year_peak:.1f} MW")
        if first_year_peak > 0:
            growth = (last_year_peak / first_year_peak - 1) * 100
            logger.debug(f"EV demand growth over horizon: {growth:.1f}%")

        return ev_demand, ev_charging, v2g_availability

    def _create_sector_shares(self, num_nodes: int) -> Dict[str, np.ndarray]:
        """Each sector's share of the demand at each node, ``{sector:
        array(num_nodes)}``, or ``{}`` without a sector distribution.

        The shares are fixed in time, so a sector's demand is the demand
        times its share: each window takes it from its own demand
        (:meth:`_sectoral_of`) instead of the run holding hours × nodes per
        sector for the whole horizon.
        """
        sys = self.primary_system

        if not sys.sector_distribution or not sys.electric_demand:
            logger.debug("No sector distribution configured. Using aggregated demand.")
            return {}

        # Convert sector_distribution keys from string to int if needed
        sector_dist = {}
        for key, value in sys.sector_distribution.items():
            node_key = int(key) if isinstance(key, str) else key
            sector_dist[node_key] = value

        sectors_list = list(sys.electric_demand.keys())
        logger.debug(f"Sectoral demand for {len(sectors_list)} sectors: {sectors_list}")
        return sector_shares(sector_dist, sectors_list, num_nodes)

    def _sectoral_of(self, demand: np.ndarray) -> Dict[str, np.ndarray]:
        """Each sector's part of *demand* (steps × nodes): the demand times
        the sector's share at each node. ``{}`` without sectors."""
        shares = getattr(self, "_sector_shares", None) or {}
        if not shares:
            return {}
        demand = np.asarray(demand, dtype=float)
        demand = demand.reshape(len(demand), -1)
        return {sector: demand * share for sector, share in shares.items()}

    # ── Fuel infrastructure and electrolyzers built by the master (#89) ──

    def _pe_enabled(self, system_config) -> bool:
        """Primary energy is on and the system has fuel sources or entry points.

        The same switch turns on the dispatch's fuel model and the master's
        fuel block."""
        return bool(self.config.enable_primary_energy and (
            system_config.primary_energy_sources
            or getattr(system_config, 'fuel_entry_points', None)))

    def _pe_inputs(self, system_config, num_nodes: int) -> dict:
        """Fuel data of ``system_config`` as ``PrimaryEnergyAdapter`` keyword
        arguments: fuel sources (annual availability × step length, since the
        fuel model prorates it per step), non-electric demand, fuel
        infrastructure, routes, penalties, outages. Shared by the dispatch
        windows and the master's fuel block, so both see the same fuel data."""
        import copy

        fuels_def = {}
        for fk, fc in system_config.fuels.items():
            fuels_def[fk] = fc.model_dump() if hasattr(fc, 'model_dump') else fc.__dict__.copy()

        if system_config.primary_energy_sources:
            pe_sources = {
                pk: (pc.model_dump() if hasattr(pc, 'model_dump') else pc.__dict__.copy())
                for pk, pc in system_config.primary_energy_sources.items()}
        else:
            # Auto-build PE sources from fuel_entry_points + storage
            pe_sources = self._build_pe_sources_from_entries(system_config, num_nodes)

        # Growth per fuel (non_electric_demand_growth, none if absent) and
        # monthly factors seasonal_factors[fuel][sector]; the sector is the
        # key's part before the first underscore.
        ne_demand = {}
        ne_growth = system_config.non_electric_demand_growth or {}
        ne_seasonal = system_config.seasonal_factors or {}
        for nk, nc in system_config.non_electric_demand.items():
            ne_demand[nk] = nc.model_dump() if hasattr(nc, 'model_dump') else nc.__dict__.copy()
            fuel_nk = ne_demand[nk].get('fuel')
            ne_demand[nk]['growth_rate'] = float(ne_growth.get(fuel_nk, 0.0))
            ne_demand[nk]['seasonal_factors'] = (
                ne_seasonal.get(fuel_nk, {}).get(nk.split('_')[0]))

        infra = system_config.fuel_infrastructure
        infra_dict = infra.model_dump() if hasattr(infra, 'model_dump') else infra.__dict__.copy()
        penalties = system_config.penalties
        penalties_dict = (penalties.model_dump() if hasattr(penalties, 'model_dump')
                          else penalties.__dict__.copy())

        # The fuel model prorates annual availability by steps / 8760; with
        # res_h-hour steps it must be by hours, hence × res_h.
        res_h = getattr(self.config.temporal, 'resolution_hours', 1)
        if res_h > 1:
            pe_sources = copy.deepcopy(pe_sources)
            for fuel_data in pe_sources.values():
                avail_list = fuel_data.get('max_availability', [])
                fuel_data['max_availability'] = [a * res_h for a in avail_list]

        return dict(
            fuels_config=pe_sources,
            non_electric_demand=ne_demand,
            infrastructure_config=infra_dict,
            transport_distances=system_config.fuel_transport_distances,
            fuels_definition=fuels_def,
            penalties_config=penalties_dict,
            discount_rate=system_config.discount_rate,
            transport_routes=system_config.fuel_transport_routes,
            outage_schedule=getattr(system_config, "outage_schedule", None),
            own_values=system_config.own_values(),
        )

    def _fuel_price_base_year(self, first_year: int) -> int:
        """Year the ``fuels`` prices hold for, from which ``price_growth_rate``
        grows them: the run's first year (``state.base_year``; *first_year*
        when no run has started)."""
        return self.state.base_year if self.state is not None else first_year

    def _master_fuel_kwargs(self, system_config, last_year: int,
                            cumulative: Optional[dict] = None) -> Optional[dict]:
        """``primary_energy`` argument of ``MasterProblemAdapter``: the fuel
        data, the run's base year (fuel price growth and disruption hours
        count from it), the last modelled year and the fuel capacity built
        before the master's first year. None when primary energy is off."""
        if not self._pe_enabled(system_config):
            return None
        return dict(
            self._pe_inputs(system_config, self._num_nodes),
            base_year=self.state.base_year,
            last_year=last_year,
            cumulative_capacities=deepcopy(cumulative) if cumulative else None,
        )

    def _store_master_fuel(self, master, result: dict, years: list[int],
                           carried: Optional[dict] = None) -> None:
        """Record the fuel storage, route and electrolyzer capacity the
        master built and that is in service in each of ``years``, on top of
        ``carried`` (what earlier myopic years built), for the dispatch.

        ``self._master_fuel_by_year[year]`` = {"storage": {fuel: {node: cap}},
        "transport": {fuel: {route: cap}}, "electrolyzer": {key: [MW per
        node]}}, 0-based like ``state.primary_energy_capacities``."""
        to_caps = getattr(master, "fuel_capacities_by_year", None)
        by_year = to_caps(result) if to_caps is not None else {}
        store = getattr(self, "_master_fuel_by_year", None)
        if store is None:
            store = self._master_fuel_by_year = {}
        for y_idx, year in enumerate(years, start=1):
            caps = deepcopy(carried) if carried else {"storage": {}, "transport": {}, "electrolyzer": {}}
            for kind in ("storage", "transport"):
                for fuel, by_idx in by_year.get(y_idx, {}).get(kind, {}).items():
                    tgt = caps.setdefault(kind, {}).setdefault(fuel, {})
                    for idx, v in by_idx.items():
                        tgt[idx] = tgt.get(idx, 0.0) + v
            for key, per_node in by_year.get(y_idx, {}).get("electrolyzer", {}).items():
                tgt = caps.setdefault("electrolyzer", {}).setdefault(key, [0.0] * len(per_node))
                for n, v in enumerate(per_node):
                    tgt[n] += v
            store[year] = caps

    def _dispatch_pe_capacities(self, year: int) -> dict:
        """Fuel storage and route capacity built by the master and in service
        in ``year`` ({kind: {fuel: {index: capacity}}}); empty without a master."""
        caps = (getattr(self, "_master_fuel_by_year", None) or {}).get(year) or {}
        current = {"storage": caps.get("storage", {}), "transport": caps.get("transport", {})}
        self.state.primary_energy_capacities = current
        return current

    @staticmethod
    def _system_with_electrolyzers(system_config, added: dict, used: Optional[dict] = None):
        """``system_config`` with ``added`` ({electrolyzer key: MW per node})
        added to the electrolyzers' ``rated_power`` and ``used`` (same
        shape) taken off their ``invest_max_power`` (a myopic year: the
        builds still in service, both times, since the build limit is on
        the capacity in service and a retired build frees its room)."""
        def _nz(d):
            return {k: v for k, v in (d or {}).items() if any(x > 1e-9 for x in v)}
        added, used = _nz(added), _nz(used)
        if not added and not used:
            return system_config
        elz = dict(system_config.electrolyzers or {})

        def _at(lst, n):
            return lst[n] if n < len(lst) else 0.0
        for key in set(added) | set(used):
            if key not in elz:
                continue
            e = elz[key]
            upd = {}
            if key in added:
                upd["rated_power"] = [float(r) + _at(added[key], n)
                                      for n, r in enumerate(e.rated_power)]
            if key in used:
                upd["invest_max_power"] = [remaining_limit(m, _at(used[key], n))
                                           for n, m in enumerate(e.invest_max_power)]
            elz[key] = e.model_copy(update=upd)
        return system_config.model_copy(update={"electrolyzers": elz})

    @staticmethod
    def _myopic_electrolyzers(builds: dict, system_config, y_idx: int) -> tuple[dict, dict]:
        """Electrolyzer power earlier myopic years built ({key: {build year
        index: MW per node}}): ``(in service in year y_idx, built in all)``,
        {key: MW per node} each. A build retires after the electrolyzer's
        ``life_time`` at its node (0 = never), as in perfect foresight."""
        in_service: dict[str, list[float]] = {}
        total: dict[str, list[float]] = {}
        elz = system_config.electrolyzers or {}
        for key, by_year in builds.items():
            life = list(getattr(elz.get(key), "life_time", None) or [])
            for b_idx, per_node in by_year.items():
                tot = total.setdefault(key, [0.0] * len(per_node))
                cur = in_service.setdefault(key, [0.0] * len(per_node))
                for n, v in enumerate(per_node):
                    tot[n] += v
                    lt = life[n] if n < len(life) else 0
                    if lt <= 0 or y_idx - b_idx < lt:
                        cur[n] += v
        return in_service, total

    def _dispatch_system(self, year: int):
        """The operational system of ``year``: ``primary_system`` with the
        electrolyzer power the master built added to each electrolyzer's
        ``rated_power`` (per node)."""
        caps = (getattr(self, "_master_fuel_by_year", None) or {}).get(year) or {}
        if not caps.get("electrolyzer"):
            return self.primary_system
        cache = getattr(self, "_dispatch_system_cache", None)
        if cache is None:
            cache = self._dispatch_system_cache = {}
        if year not in cache:
            cache[year] = self._system_with_electrolyzers(
                self.primary_system, caps["electrolyzer"])
        return cache[year]

    def _build_ev_config(
        self,
        year_idx: int,
        window_start_hour: int,
        window_hours: int,
        resolution_hours: int = 1,
    ) -> Optional[Dict]:
        """Build aggregated EV config data for a specific window.

        Aggregates per-category EV data into a single EVConfig-compatible dict
        that maps to the Julia EVConfig struct.

        Args:
            year_idx: Year index (0-based)
            window_start_hour: Start hour within the year
            window_hours: Number of hours in this window
            resolution_hours: Time step (h); the hourly profiles are averaged
                to it, since Julia indexes them by step like the demand

        Returns:
            Dictionary with EVConfig fields, or None if no EV data
        """
        sys = self.primary_system
        if not sys.ev_categories or self._ev_charging_profiles is None:
            return None

        num_nodes = self._num_nodes
        hours_per_year = HOURS_STD_YEAR

        # Compute absolute hour offsets for slicing full-horizon arrays
        abs_start = year_idx * hours_per_year + window_start_hour
        abs_end = abs_start + window_hours

        # Fleet of this year: the same S-curve the profiles were generated
        # with, so the fleet limits (charge power, SOC capacity, V2G) match
        # the driving consumption. The base-year quantities alone fall far
        # short of the grown consumption in later years.
        base_year, target_year = getattr(self, "_ev_years", (2025, 2050))
        year = base_year + year_idx
        fleet: dict[str, np.ndarray] = {}
        for cat_name, cat in sys.ev_categories.items():
            qty = np.zeros(num_nodes)
            src = sys.ev_quantity.get(cat_name, [])
            qty[:min(len(src), num_nodes)] = src[:num_nodes]
            fleet[cat_name] = qty * fleet_growth_factor(
                cat.model_dump(), year, base_year, target_year)
        total_vehicles = sum(fleet.values()) if fleet else np.zeros(num_nodes)

        if np.sum(total_vehicles) < 1:
            return None

        # The Julia EVConfig holds one parameter set for the whole fleet:
        # vehicle-weighted means keep the fleet's total battery energy and
        # charge / V2G power exact; efficiencies and min SOC are weighted by
        # battery energy.
        n_cat = {k: float(v.sum()) for k, v in fleet.items()}
        n_all = sum(n_cat.values())
        cats = sys.ev_categories

        def _per_vehicle(attr):
            return sum(n_cat[k] * getattr(cats[k], attr) for k in cats) / n_all

        battery_kwh = _per_vehicle("battery_capacity")
        e_cat = {k: n_cat[k] * cats[k].battery_capacity for k in cats}
        e_all = sum(e_cat.values()) or 1.0

        def _per_energy(attr):
            return sum(e_cat[k] * getattr(cats[k], attr) for k in cats) / e_all

        charge_kw = _per_vehicle("charging_power")
        v2g_kw = _per_vehicle("v2g_power")

        try:
            avail_profile = self._v2g_availability_profiles
            charge_profile = self._ev_charging_profiles

            # Julia caps V2G at v2g_kw · N / 1000 · availability. The profiles
            # give the available V2G power in MW, so availability is that power
            # over the fleet's rated V2G power (fraction of the fleet's V2G
            # capability on offer that hour).
            avail_arr = np.ones((window_hours, num_nodes))
            driving_arr = np.zeros((window_hours, num_nodes))

            if avail_profile is not None and len(avail_profile) > abs_start:
                slice_end = min(abs_end, len(avail_profile))
                v2g_mw = np.zeros((window_hours, num_nodes))
                for n in range(num_nodes):
                    for cat_name in sys.ev_categories:
                        col_key = f"Node_{n+1}_{cat_name}"
                        if col_key in avail_profile.columns:
                            v2g_mw[:slice_end - abs_start, n] += (
                                avail_profile[col_key].values[abs_start:slice_end]
                            )
                rated_mw = v2g_kw * total_vehicles / 1000.0
                avail_arr = np.divide(v2g_mw, rated_mw,
                                      out=np.zeros_like(v2g_mw), where=rated_mw > 0)

            if charge_profile is not None and len(charge_profile) > abs_start:
                # Driving consumption from charging profiles
                for n in range(num_nodes):
                    for cat_name in sys.ev_categories:
                        col_key = f"Node_{n+1}_{cat_name}"
                        if col_key in charge_profile.columns:
                            slice_end = min(abs_end, len(charge_profile))
                            if abs_start < slice_end:
                                # generate_ev_profiles already yields MW (MWh
                                # per hour), the unit Julia expects; dividing
                                # by 1000 again made EV load ~vanish.
                                driving_arr[:slice_end - abs_start, n] += (
                                    charge_profile[col_key].values[abs_start:slice_end]
                                )

            if resolution_hours > 1:
                avail_arr = aggregate_to_resolution(avail_arr, target_hours=resolution_hours)
                driving_arr = aggregate_to_resolution(driving_arr, target_hours=resolution_hours)

            warned = self.__dict__.setdefault("_ev_loss_warned", set())
            for name, pen in ([(s.system, s.penalties) for s in sys.merged_systems]
                              or [(sys.name, sys.penalties)]):
                if pen.ev_loss >= pen.loss_of_load or name in warned:
                    continue
                warned.add(name)
                logger.warning(
                    f"System '{name}': ev_loss ({pen.ev_loss:g} $/MWh) is below "
                    f"loss_of_load ({pen.loss_of_load:g} $/MWh). The dispatch leaves EV "
                    f"driving unsupplied whenever generating costs more than ev_loss."
                )

            return {
                'num_vehicles': total_vehicles,
                'battery_capacity_kwh': battery_kwh,
                'max_charge_power_kw': charge_kw,
                'max_discharge_power_kw': v2g_kw,
                'charge_efficiency': _per_energy("efficiency_charge"),
                'discharge_efficiency': _per_energy("efficiency_discharge"),
                'min_soc': _per_energy("min_soc"),
                'max_soc': 1.0,
                'target_soc': 0.8,
                # EV_initial_soc (fraction per node); 80 % where not given
                'initial_soc_fraction': [
                    float(sys.ev_initial_soc[n]) if n < len(sys.ev_initial_soc or []) else 0.8
                    for n in range(num_nodes)],
                'availability_profile': avail_arr,
                'driving_consumption_profile': driving_arr,
                'v2g_compensation': 0.0,
                'loss_penalty': sys.penalties.ev_loss,
            }
        except Exception as e:
            logger.warning(f"Failed to build EV config: {e}")
            return None

    def _extract_year_demand(
        self,
        full_demand: np.ndarray,
        year_idx: int,
        hours_per_year: int = HOURS_STD_YEAR,
    ) -> np.ndarray:
        """Extract demand for a specific year from the full horizon demand.

        Args:
            full_demand: Full demand array for all years
            year_idx: Year index (0-based)
            hours_per_year: Hours per year (default HOURS_STD_YEAR)

        Returns:
            Demand array for the specified year
        """
        start_hour = year_idx * hours_per_year
        end_hour = min(start_hour + hours_per_year, full_demand.shape[0])

        if end_hour > start_hour:
            return full_demand[start_hour:end_hour, :]
        else:
            # Use first year if index out of range
            logger.warning(f"Year index {year_idx} out of range. Using first year.")
            return full_demand[:hours_per_year, :]

    def _renewable_available(
        self,
        units,
        hours: int,
        num_nodes: int,
        year_idx: int = 0,
    ) -> np.ndarray:
        """Renewable power available per step and node, ``(hours, nodes)``.

        ``units`` yields ``(availability_key, rated_per_node)``. Each unit
        counts ``rated × availability``, with the profile read like the
        dispatch reads it: year ``year_idx``'s block (horizon hour, wrapping
        around a shorter profile), and 1.0 in every hour for a unit without a
        profile (the dispatch runs such a unit at full capacity), × its
        scheduled outages in that year (``outage_schedule``, as the dispatch
        folds them in). A unit with a reservoir has no more energy than its
        water gives (:meth:`_reservoir_energy`): above it, its power is
        lower by the same factor in every step.
        """
        from esfex.bridge.converters import unit_outage_factors
        cache = getattr(self, '_availability_cache', None) or {}
        sched = getattr(self.primary_system, "outage_schedule", None) or []
        water = self._reservoir_energy(hours, num_nodes, year_idx)
        re_available = np.zeros((hours, num_nodes))
        for avail_key, rated in units:
            rated = np.asarray(rated, dtype=float)[:num_nodes]
            if not np.any(rated > 0):
                continue
            availability = cache.get(avail_key)
            if availability is None or len(availability) == 0:
                block = np.ones(hours)
            else:
                block = _profile_year_block(np.asarray(availability, dtype=float),
                                            year_idx, hours)
            outages = unit_outage_factors(sched, "generator", [avail_key],
                                          year_idx * HOURS_STD_YEAR, hours)
            for n in range(len(rated)):
                if rated[n] <= 0:
                    continue
                if block.ndim == 1:
                    a = block
                elif n < block.shape[1]:
                    a = block[:, n]
                else:
                    continue
                for key in ((1, 0), (1, n + 1)):
                    if key in outages:
                        a = a * outages[key][:len(a)]
                power = rated[n] * a
                energy = water.get((avail_key, n))
                if energy is not None and power.sum() > energy:
                    power = power * (energy / power.sum())
                re_available[:, n] += power
        return re_available

    def _reservoir_energy(self, hours: int, num_nodes: int,
                          year_idx: int = 0) -> dict[tuple[str, int], float]:
        """Energy (MWh) the water of the year gives each reservoir,
        ``{(generator key, node): MWh}``: its inflow, and all the water of the
        reservoirs that discharge into it (``cascade_downstream``, at its
        first node with a reservoir), × its turbine efficiency. No inflow
        file is no inflow, as in the model. A year ends at the level it
        starts with, so the stored water adds nothing; evaporation is left
        out."""
        cache = getattr(self, "_inflow_cache", None) or {}
        reservoirs = {
            key: [n for n, c in enumerate(gen.reservoir_capacity[:num_nodes]) if c > 0]
            for key, gen in self.primary_system.generators.items()
            if any(c > 0 for c in (gen.reservoir_capacity or []))}
        if not reservoirs:
            return {}
        gens = self.primary_system.generators
        inflow = {}
        for key, nodes in reservoirs.items():
            profile = cache.get(key)
            block = (np.zeros((hours, 1)) if profile is None or len(profile) == 0
                     else _profile_year_block(np.asarray(profile, dtype=float), year_idx, hours))
            if block.ndim == 1:
                block = block[:, None]
            inflow[key] = {n: float(block[:, n].sum()) if n < block.shape[1] else 0.0
                           for n in nodes}

        def water(key: str, node: int, below: frozenset = frozenset()) -> float:
            total = inflow[key][node]
            if node != reservoirs[key][0]:
                return total
            for up, nodes in reservoirs.items():
                if up in below or up == key or gens[up].cascade_downstream != gens[key].name:
                    continue
                total += sum(water(up, n, below | {key}) for n in nodes)
            return total

        def efficiency(key: str, node: int) -> float:
            values = gens[key].reservoir_turbine_efficiency or []
            return float(values[node]) if node < len(values) else 0.9

        return {(key, n): water(key, n) * efficiency(key, n)
                for key, nodes in reservoirs.items() for n in nodes}

    def _existing_renewables(self, num_nodes: int):
        """``(key, MW per node)`` of the configured renewable generators as
        the first year has them in service (:func:`existing_power_in_service`):
        nothing where a unit enters service later or is past its
        ``life_time``, and otherwise its power shrunk by its age, as the
        dispatch and the master's days count an existing unit. A unit past
        its lifetime that the master may keep (life extension) is a decision
        of the master and does not count, as in the master's own count of the
        existing renewables (``existing_vre_available``)."""
        def in_service(gen):
            # No power past the end of the unit's own list (the nodes of a
            # development zone): the helper would repeat its last value
            power = [float(p) for p in gen.rated_power[:num_nodes]]
            power += [0.0] * (num_nodes - len(power))
            return existing_power_in_service(
                {"rated_power": power, "initial_age": gen.initial_age,
                 "life_time": gen.life_time, "degradation_rate": gen.degradation_rate},
                "rated_power", num_nodes, 0)

        return [
            (key, in_service(gen))
            for key, gen in self.primary_system.generators.items()
            if gen.type == "Renewable"
        ]

    @staticmethod
    def _usable_renewable(re_available: np.ndarray, demand: np.ndarray) -> float:
        """Renewable energy (MWh) the nodes given can use, ``(hours, nodes)``
        both: each hour, what they have available together up to what they
        demand together. The network takes a node's surplus to the others, so
        only what passes the demand of them all is lost."""
        return float(np.minimum(re_available.sum(axis=1), demand.sum(axis=1)).sum())

    def _calculate_initial_re_penetration(
        self,
        first_year_demand: np.ndarray,
    ) -> float:
        """Initial RE penetration of the whole run, before any solve.

        The RE share is renewable over total generation (:func:`re_share`).
        Generation is taken to meet the demand each timestep: the renewable
        part is what the renewables of a system have available up to the
        demand of the system (:meth:`_usable_renewable`; the excess is
        curtailed) and fossil units make up the rest, so the share is
        Σ usable RE / Σ demand. The systems of a merged run count each
        against its own demand (:meth:`_calculate_per_system_initial_re`).
        A renewable unit without an availability profile counts at full
        capacity, and scheduled outages apply, as in the dispatch.

        Args:
            first_year_demand: Demand array for first year (hours × nodes)

        Returns:
            Initial RE penetration as fraction (0-1)
        """
        demand = first_year_demand.sum()
        if demand <= 0:
            return 0.0
        shares = self._calculate_per_system_initial_re(first_year_demand)
        nodes = self._initial_share_nodes(first_year_demand.shape[1])
        initial_re = float(sum(
            shares[name] * first_year_demand[:, span].sum()
            for name, span in nodes.items()) / demand)
        logger.debug(f"Calculated initial RE penetration: {initial_re:.2%} "
                     f"(demand: {demand:.0f})")
        return initial_re

    def _estimate_achievable_re(
        self,
        units_config: dict[str, Any],
        year_demand: np.ndarray,
        year_idx: int = 0,
        nodes: Optional[list[int]] = None,
    ) -> float:
        """Upper bound on RE penetration the FIXED yearly plan can deliver,
        over the whole network or over ``nodes`` (one system of a merged run:
        its own renewables against its own demand).

        usable_re = min(Σ rated×availability, Σ demand) per timestep over
        those nodes (``_usable_renewable``), summed and divided by demand —
        the same dispatch-estimate convention as
        ``_calculate_initial_re_penetration`` and the master's energy-based RE
        constraint, but evaluated against the cumulative (post-investment)
        capacities for this year.

        Used to cap the operational RE target: the master passes an aspirational
        target ramp (linear → 100%) that the least-cost plan does not meet until
        existing fossil retires (~2036). The operational cannot build capacity,
        so penalizing it against the aspirational target produces a phantom
        fre_penetration slack. Capping at the achievable level removes it without
        changing physical dispatch (RE is still fully used via curtailment_cost).
        Profiles are read like the dispatch reads them (``_renewable_available``).
        """
        hours, num_nodes = year_demand.shape
        re_available = self._fleet_renewable_available(
            units_config, hours, num_nodes, year_idx)
        demand = year_demand[:hours]
        if nodes is not None:
            re_available = re_available[:, nodes]
            demand = demand[:, nodes]
        usable_re = self._usable_renewable(re_available, demand)
        total_demand = float(demand.sum())
        return usable_re / total_demand if total_demand > 0 else 0.0

    def _fleet_renewable_available(self, units_config: dict[str, Any], hours: int,
                                   num_nodes: int, year_idx: int = 0) -> np.ndarray:
        """Renewable power the year's fleet has available per hour and node,
        ``(hours, nodes)`` in MW: the renewable units of *units_config* (the
        existing ones and the plan's builds up to the year), each at its
        rated power × its availability (``_renewable_available``)."""
        b2n = getattr(self, '_bus_to_node', None)
        units = []
        for ukey, udata in units_config.items():
            if udata.get("type") != "Renewable":
                continue
            rated = udata.get("rated_power", []) or []
            if not rated or sum(rated) <= 0:
                continue
            # Investment units are keyed "inv_<tech_key>"; their availability
            # lives in the cache under the bare technology key. Existing units
            # use their own gen_key directly.
            avail_key = ukey[4:] if ukey.startswith("inv_") else ukey
            # rated_power may be per-node (existing gens, len == num_nodes) or
            # per-bus (investment units, len == num_buses). Availability and
            # demand here are per-node, so aggregate rated to per-node first —
            # otherwise per-bus arrays get indexed as if they were per-node,
            # reading only the first num_nodes buses and grossly undercounting.
            arr = list(rated)
            rated_per_node = np.zeros(num_nodes)
            if len(arr) == num_nodes:
                rated_per_node = np.asarray(arr[:num_nodes], dtype=float)
            elif b2n is not None and len(arr) == len(b2n):
                for b, cap in enumerate(arr):
                    nidx = b2n[b]
                    if 0 <= nidx < num_nodes:
                        rated_per_node[nidx] += float(cap)
            else:
                m = min(len(arr), num_nodes)
                rated_per_node[:m] = arr[:m]
            units.append((avail_key, rated_per_node))
        return self._renewable_available(units, hours, num_nodes, year_idx)

    def _record_plan_limits(self, result: dict, years: list[int], first: int = 0,
                            anchors: Optional[dict[str, float]] = None) -> None:
        """Keep what the dispatch takes from a solved master besides its
        builds. The capital the plan pays in each year of its budget
        (``budget_investment``, $; a myopic master may pay in the years
        before its own, so the years add up), from which the dispatch's
        operating budget follows with ``budget_scope: total``
        (``_dispatch_operating_budget``). And each system's renewable
        generation over demand per year (``re_demand_share_by_system``; one
        system: ``"global"``), from which the growth cap of a dispatch year
        is measured when the year before it was not dispatched
        (``_dispatch_re_caps``). *years* are the run's, *first* the index in
        them of the master's first year; *anchors* the share of each system
        before the first year (the initial share, the master's own anchor)."""
        for y, money in (result.get("budget_investment") or {}).items():
            k = first + int(y) - 1
            if 0 <= k < len(years):
                self._plan_budget_investment[years[k]] = (
                    self._plan_budget_investment.get(years[k], 0.0) + float(money))
        for sname, shares in (result.get("re_demand_share_by_system") or {}).items():
            by_year = self._plan_re_share.setdefault(str(sname), {})
            for k, share in enumerate(np.atleast_1d(shares)):
                if first + k < len(years):
                    by_year[years[first + k]] = float(share)
        for sname, share in (anchors or {}).items():
            self._plan_re_share.setdefault(str(sname), {})[years[0] - 1] = min(
                max(float(share), 0.0), 1.0)

    def _dispatch_operating_budget(self, year: int) -> Optional[tuple[float, Optional[float], str]]:
        """The operating budget of the dispatch of *year*: ``(budget in $,
        price of a $ above it, the setting it comes from)``, or None without
        one. ``max_annual_operating_cost`` when the system sets it (price
        None: the dispatch's own, 1000 $ per $). Otherwise, when the
        master's budget covers the operation too (``budget_scope: total``),
        what the capital the plan pays that year leaves of
        ``max_annual_investment``, at the master's price of a $ over the
        budget (``penalties.investment_budget_violation``): the year the
        plan budgeted is the year the dispatch operates."""
        primary = self.primary_system
        own = getattr(primary, 'max_annual_operating_cost', None)
        if own is not None:
            return float(own), None, "max_annual_operating_cost"
        budget = getattr(primary, 'max_annual_investment', None)
        invested = self._plan_budget_investment.get(year)
        if (budget is None or invested is None
                or getattr(primary, 'budget_scope', 'investment') != "total"):
            return None
        return (max(float(budget) - invested, 0.0),
                float(primary.penalties.investment_budget_violation), "max_annual_investment")

    def _dispatch_re_caps(self, year: int,
                          systems: list[tuple[str, list[int]]]) -> list[RECap]:
        """The RE growth cap of each of the dispatch's *systems* in *year*
        (``max_annual_increment``, as the master's RE-3b): its renewable
        generation over demand may pass that of the year before by the
        increment. The year before is the dispatch's own; where it was not
        dispatched (the first year, a year left out of the run), the
        plan's, which before the first year is the initial share. No cap
        outside a development run, for a system whose increment is 1 or
        more, or without a share to measure it from."""
        if self.config.simulation_mode != "development" or not self._plan_re_share:
            return []
        caps = []
        for sname, nodes in systems:
            if len(systems) > 1 and sname in self.config.systems:
                max_inc = self._system_re_policy(sname)[2]
            else:
                max_inc = float(getattr(self.primary_system, 'max_annual_increment', 0.10))
            if max_inc >= 1.0:
                continue
            anchor, source = self._dispatch_re_share.get(year - 1, {}).get(sname), "dispatch"
            if anchor is None:
                plan = self._plan_re_share.get(sname)
                if plan is None and len(self._plan_re_share) == 1 and len(systems) == 1:
                    plan = next(iter(self._plan_re_share.values()))
                anchor, source = (plan or {}).get(year - 1), "plan"
            if anchor is None:
                continue
            caps.append(RECap(sname, list(nodes), anchor + max(max_inc, 0.0), anchor, source))
        return caps

    def _dispatch_system_nodes(self, year: int, num_nodes: int) -> list[tuple[str, list[int]]]:
        """The systems of the dispatch with their nodes (0-indexed): one per
        system of a merged multi-system run, with its own nodes and its
        development-zone nodes as its CO2 budget counts them
        (``co2_budget_by_system``); otherwise one with every node."""
        budgets = getattr(self._dispatch_system(year), "co2_budget_by_system", None) or []
        if len(budgets) < 2:
            return [(self.system_name, list(range(num_nodes)))]
        return [(b.system,
                 [n for n in [*range(b.first_node, b.first_node + b.num_nodes), *b.extra_nodes]
                  if n < num_nodes])
                for b in budgets]

    def _system_re_policy(self, name: str) -> tuple[float, float, float]:
        """System *name*'s own RE policy, as its configuration sets it: the
        target of the last year (``target_re_penetration``; the targets of
        its years are in ``_re_target_paths``) and the least and most its
        share may grow a year (``min_annual_increment``,
        ``max_annual_increment``). A merged run keeps each system's, as it
        keeps each system's CO2 budget."""
        system = self.config.systems[name]
        return (float(system.target_re_penetration or 0.0),
                float(system.min_annual_increment), float(system.max_annual_increment))

    def _re_target_paths(self, years: list[int], ranges: list[tuple],
                         initial_re: float) -> list[list[float]]:
        """Each system's RE target in each of *years* (RE-1), a list per
        system: the systems of *ranges* (``(name, first bus, buses, initial
        share, ...)``) in their order or, without any, the run's one system
        from *initial_re*. Perfect foresight asks for the declared years
        only (``re_declared_targets``); a myopic run follows the path between
        them (``re_target_trajectory``)."""
        myopic = getattr(self.config.master_problem, "planning_mode", None) == "myopic"
        path = re_target_trajectory if myopic else re_declared_targets
        systems = ([(self.config.systems[rng[0]], rng[3]) for rng in ranges]
                   or [(self.primary_system, initial_re)])
        return [path(initial, re_target_positions(
                         float(system.target_re_penetration or 0.0),
                         system.target_re_penetration_by_year, years),
                     len(years), float(system.min_annual_increment),
                     float(system.max_annual_increment))
                for system, initial in systems]

    def _warn_re_targets_outside_plan(self, years: list[int]) -> None:
        """Say which systems declare RE targets by year with none of those
        years in the plan: nothing is asked of their share."""
        for name, system in self.config.systems.items():
            declared = sorted(system.target_re_penetration_by_year)
            if declared and not any(years[0] <= y <= years[-1] for y in declared):
                logger.warning(
                    f"System {name}: target_re_penetration_by_year names "
                    f"{', '.join(map(str, declared))}, outside the planned years "
                    f"{years[0]}-{years[-1]}: no year of the plan is asked for them")

    def _initial_share_nodes(self, num_nodes: int) -> dict[str, slice]:
        """The nodes of each system of the run (one system: all of them)."""
        offsets = self._system_node_offsets or {}
        if len(offsets) <= 1:
            return {next(iter(offsets), self.system_name): slice(0, num_nodes)}
        ends = [*list(offsets.values())[1:], num_nodes]
        return {name: slice(start, end)
                for (name, start), end in zip(offsets.items(), ends)}

    def _calculate_per_system_initial_re(
        self,
        first_year_demand: np.ndarray,
    ) -> dict[str, float]:
        """Initial RE penetration of each system: the renewable energy its
        demand can take each timestep (:meth:`_usable_renewable`) over its
        demand, as :meth:`_calculate_initial_re_penetration` describes.

        Args:
            first_year_demand: Demand array for first year (hours × nodes)

        Returns:
            Dict mapping system name to initial RE penetration (0-1)
        """
        hours, num_nodes = first_year_demand.shape
        re_available = self._renewable_available(
            self._existing_renewables(num_nodes), hours, num_nodes)
        result = {}
        for name, nodes in self._initial_share_nodes(num_nodes).items():
            demand = first_year_demand[:, nodes]
            total = float(demand.sum())
            usable = self._usable_renewable(re_available[:, nodes], demand)
            result[name] = min(1.0, max(0.0, usable / total)) if total > 0 else 0.0
            logger.debug(f"  System '{name}' initial RE: {result[name]:.2%} "
                         f"(usable RE: {usable:.0f}, demand: {total:.0f})")
        return result

    def _bus_pairs_to_node_flows(self, pair_series: dict, num_nodes: int) -> np.ndarray:
        """Sum ``{(from_bus, to_bus): series}`` into a ``[from_node, to_node, step]`` array.

        The LP keys power flows by operational bus index; map both ends
        through ``bus_to_node`` and drop lines inside a node.
        """
        n_steps = max((len(v) for v in pair_series.values()), default=0)
        out = np.zeros((num_nodes, num_nodes, n_steps))
        for (i, j), series in pair_series.items():
            nodes = self._bus_pair_nodes(i, j)
            if nodes is None or nodes[0] >= num_nodes or nodes[1] >= num_nodes:
                continue
            out[nodes[0], nodes[1], :len(series)] += series
        return out

    def _bus_pair_nodes(self, i: int, j: int) -> Optional[tuple[int, int]]:
        """(from_node, to_node) of a bus pair; None for intra-node or unknown buses."""
        b2n = self._bus_to_node
        if b2n is None:
            ni, nj = i, j
        else:
            if not (0 <= i < len(b2n) and 0 <= j < len(b2n)):
                return None
            ni, nj = b2n[i], b2n[j]
        if ni == nj or ni < 0 or nj < 0:
            return None
        return ni, nj

    def _aggregate_buses_to_nodes(self, arr, method="sum"):
        """Aggregate bus-level array to node-level.

        Args:
            arr: Array with a bus dimension (2D: [bus, hours] or 3D: [gen/bat, bus, hours])
            method: 'sum' for quantities; 'max' for the largest value among
                a node's buses (prices, angles), which may be negative

        Returns:
            Array with bus dimension replaced by node dimension, or arr unchanged
            if no aggregation is needed.
        """
        if arr is None or self._bus_to_node is None:
            return arr
        n_nodes = self._num_nodes
        b2n = self._bus_to_node
        n_bus = len(b2n)

        # Determine which axis is the bus axis based on shape
        if arr.ndim == 2:
            # (bus, hours) → bus_axis=0
            if arr.shape[0] != n_bus:
                return arr
            result = np.zeros((n_nodes, arr.shape[1]), dtype=arr.dtype)
            seen = np.zeros(n_nodes, dtype=bool)
            for b in range(n_bus):
                ni = b2n[b]
                if method == "max":
                    # The first bus sets the node's value: a maximum started
                    # at zero would lose every negative price or angle
                    result[ni] = np.maximum(result[ni], arr[b]) if seen[ni] else arr[b]
                    seen[ni] = True
                else:
                    result[ni] += arr[b]
        elif arr.ndim == 3:
            # (gen/bat, bus, hours) → bus_axis=1
            if arr.shape[1] != n_bus:
                return arr
            result = np.zeros((arr.shape[0], n_nodes, arr.shape[2]), dtype=arr.dtype)
            seen = np.zeros(n_nodes, dtype=bool)
            for b in range(n_bus):
                ni = b2n[b]
                if method == "max":
                    result[:, ni, :] = (np.maximum(result[:, ni, :], arr[:, b, :])
                                        if seen[ni] else arr[:, b, :])
                    seen[ni] = True
                else:
                    result[:, ni, :] += arr[:, b, :]
        else:
            return arr

        return result

    def _preload_availability_profiles(self, num_nodes: int) -> dict:
        """Preload all availability profiles once at startup.

        A configured ``availability_file`` that cannot be resolved or found
        is an error (a generator used to be dropped from the dispatch, a
        technology to crash with a KeyError). A renewable unit with no file
        at all runs at capacity factor 1.0 in every hour, which is right for
        dispatchable renewables (biomass, geothermal, reservoir hydro) but
        not for solar or wind: it is logged once per unit
        (:func:`_warn_flat_renewable`).

        Args:
            num_nodes: Number of nodes in the system

        Returns:
            Dictionary mapping gen_key -> availability array
        """
        from esfex.io.demand import load_run_availability
        from pathlib import Path

        cache = {}
        sys = self.primary_system
        config_dir = Path(self.config_path).parent if self.config_path else Path('.')
        date_start = self._data_start().strftime("%d/%m/%Y %H:%M")
        offsets = getattr(self, "_system_node_offsets", None) or {}
        loaders: dict = {}

        def _load(kind: str, key: str, avail_file: str, unit_key: Optional[str] = None):
            # Same reader as the dispatch's fallback (load_run_availability):
            # path resolved like demand paths, hourly, data calendar; the
            # columns are the unit's own system's nodes (_system_profile_loader)
            file_key = str(avail_file)
            if file_key not in loaders:
                loaders[file_key] = _system_profile_loader(
                    offsets, num_nodes, lambda cnt: load_run_availability(
                        config_dir, avail_file, cnt, date_start,
                        owner=f"{kind} {key!r}"), fill=1.0)
            cache[key] = loaders[file_key](unit_key or key, file_key)
            # Also index by the original availability_file string so that
            # virtual generators can look up by file path directly.
            cache[avail_file] = cache[key]

        for gen_key, gen in sys.generators.items():
            avail_file = getattr(gen, 'availability_file', None)
            if avail_file:
                _load("Generator", gen_key, avail_file)
            elif (gen.type == "Renewable"
                  and not any(c > 0 for c in (gen.reservoir_capacity or []))
                  and any(p > 0 for p in gen.rated_power)):
                _warn_flat_renewable("Generator", gen_key)

        # Also preload technology availability profiles
        for tech_key, tech in sys.technologies.items():
            avail_file = getattr(tech, 'availability_file', None)
            if avail_file:
                _load("Technology", tech_key, avail_file)
            elif tech.type == "Renewable" and any(p > 0 for p in tech.invest_max_power):
                _warn_flat_renewable("Technology", tech_key)

        # Batteries and battery technologies (factor on charge/discharge
        # power), under their own keys so they cannot shadow a generator's
        for bat_key, bat in sys.batteries.items():
            if bat.availability_file:
                _load("Battery", battery_availability_key(bat_key), bat.availability_file,
                      unit_key=bat_key)
        for bt_key, bat_tech in sys.battery_technologies.items():
            if bat_tech.availability_file:
                _load("Battery technology", battery_technology_availability_key(bt_key),
                      bat_tech.availability_file, unit_key=bt_key)

        logger.debug(f"Loaded {len(loaders)} unique availability files for {len(cache)} units/technologies")
        return cache

    def _preload_inflow_profiles(self, num_nodes: int) -> dict:
        """Preload all reservoir inflow profiles once at startup.

        Args:
            num_nodes: Number of nodes in the system

        Returns:
            Dictionary mapping gen_key -> inflow array (hours x nodes, MW-eq)
        """
        from esfex.io.demand import load_inflow_profile
        from pathlib import Path

        cache = {}
        sys = self.primary_system
        config_dir = Path(self.config_path).parent if self.config_path else Path('.')
        date_start = self._data_start().strftime("%d/%m/%Y %H:%M")
        offsets = getattr(self, "_system_node_offsets", None) or {}
        loaders: dict = {}

        for gen_key, gen in sys.generators.items():
            inflow_file = getattr(gen, 'reservoir_inflow_file', None)
            if not inflow_file:
                continue

            inflow_path = config_dir / inflow_file
            if not inflow_path.exists():
                inflow_path = Path(inflow_file)

            file_key = str(inflow_path.resolve())
            if file_key not in loaders:
                # Columns are the unit's own system's nodes; no inflow elsewhere
                loaders[file_key] = _system_profile_loader(
                    offsets, num_nodes, lambda cnt, path=inflow_path: load_inflow_profile(
                        path, temporal_resolution_hours=1, num_nodes=cnt,
                        date_start=date_start), fill=0.0)
            try:
                cache[gen_key] = loaders[file_key](gen_key, file_key)
            except Exception as e:
                logger.warning(f"Failed to load inflow for {gen.name}: {e}")

        if cache:
            logger.debug(f"Loaded {len(loaders)} unique inflow files for {len(cache)} generators")
        return cache

    def _generate_rooftop_solar(
        self,
        num_nodes: int,
        total_hours: int,
        years_range: list[int],
        start_year: int,
    ) -> Optional[np.ndarray]:
        """Generate rooftop solar generation array for all years.

        Follows the legacy main.py pattern: compute S-curve adoption per year,
        multiply by availability profile and installed capacity to get generation.

        Returns:
            Array of shape (total_hours, num_nodes) with rooftop generation (MW),
            or None if below threshold.
        """
        from rooftex import RooftopConfig, generate_profiles

        sys = self.primary_system
        cfg = sys.rooftop_solar_config

        # A None entry (a merged run's node of a system that leaves the list
        # unset) takes rooftex's default there: initial adoption 0.05, and
        # the potential rooftex draws when the systems/size lists are unset.
        systems_pn = list(cfg.systems_per_node or [])
        sizes = list(cfg.avg_system_size or [])
        partial_size = None in systems_pn or None in sizes
        init = cfg.initial_adoption or None
        if init is not None:
            init = [_ROOFTEX_DEFAULT_INITIAL_ADOPTION if v is None else v for v in init]

        # Generate base availability profile and adoption factors
        _rooftop_cfg = RooftopConfig(
            num_nodes=num_nodes,
            hours=HOURS_STD_YEAR,
            base_year=start_year,
            target_year=years_range[-1] if years_range else start_year + 25,
            adoption_scenario=cfg.adoption_scenario,
            weather_variability=cfg.weather_variability,
            seed=cfg.simulation_seed,
            performance_ratio=cfg.performance_ratio,
            # Unset (or empty, as the Studio writes them) → rooftex defaults:
            # potential drawn per node, default scenario rates and caps.
            initial_adoption=init,
            systems_per_node=None if partial_size else (systems_pn or None),
            avg_system_size_kw=None if partial_size else (sizes or None),
            adoption_rates=cfg.adoption_rates or None,
            max_adoption=cfg.max_adoption or None,
        )
        _rooftop_result = generate_profiles(_rooftop_cfg)
        rooftop_availability = _rooftop_result.availability
        rooftop_adoption = _rooftop_result.adoption_factors
        rooftop_potential = (
            list(_rooftop_result.max_potential_mw)
            if hasattr(_rooftop_result.max_potential_mw, '__iter__')
            else [_rooftop_result.max_potential_mw] * num_nodes
        )
        if partial_size:
            # Nodes with both values keep systems × size; the rest keep the
            # potential rooftex drew.
            for n in range(min(num_nodes, len(systems_pn), len(sizes))):
                if systems_pn[n] is not None and sizes[n] is not None:
                    rooftop_potential[n] = systems_pn[n] * sizes[n] / 1000.0

        # Configured max potential where set (None: rooftex's)
        if sys.rooftop_max_potential:
            for n, v in enumerate(sys.rooftop_max_potential[:num_nodes]):
                if v is not None:
                    rooftop_potential[n] = float(v)

        target_year = cfg.target_year
        base_year = cfg.base_year if hasattr(cfg, 'base_year') else start_year

        # Compute generation for all years
        rooftop_gen = np.zeros((total_hours, num_nodes))
        for year_idx, year in enumerate(years_range):
            year_start = year_idx * HOURS_STD_YEAR
            year_end = min(year_start + HOURS_STD_YEAR, total_hours)
            year_hours = year_end - year_start

            years_diff = year - base_year
            total_years = target_year - base_year
            progress_factor = min(1.0, years_diff / total_years) if total_years > 0 else 0
            s_curve_factor = 1 / (1 + np.exp(-10 * (progress_factor - 0.5)))

            current_adoption = rooftop_adoption * s_curve_factor
            installed_capacity = np.array(rooftop_potential) * current_adoption

            # Apply degradation
            degradation_rate = getattr(cfg, 'degradation_rate', 0.005)
            degradation_factor = 1.0 - (degradation_rate * years_diff / 2)
            installed_capacity = installed_capacity * degradation_factor

            # Tile availability to cover year hours
            avail = np.tile(rooftop_availability[:HOURS_STD_YEAR], (year_hours // HOURS_STD_YEAR + 1, 1))[:year_hours]

            for node in range(num_nodes):
                rooftop_gen[year_start:year_end, node] = installed_capacity[node] * avail[:, node]

        total_installed = np.max(np.sum(rooftop_gen, axis=1))
        if total_installed < 1.0:
            logger.debug(f"Rooftop solar below threshold: {total_installed:.2f} MW peak")
            return None

        return rooftop_gen

    def _gather_units(self) -> dict[str, Any]:
        """Gather all unit configurations from the system."""
        units = {}

        # Add generators
        for key, gen in self.primary_system.generators.items():
            units[key] = gen.model_dump()
            units[key]["_type"] = "generator"

        # Add batteries
        for key, bat in self.primary_system.batteries.items():
            units[key] = bat.model_dump()
            units[key]["_type"] = "battery"

        return units

    def _solve_master_problem(
        self,
        years_range: list[int],
        demand: np.ndarray,
        hours: int,
        num_nodes: int,
        ev_demand: Optional[np.ndarray] = None,
        total_demand: Optional[np.ndarray] = None,
    ) -> tuple[Optional[dict], Optional[dict]]:
        """
        Solve the master problem for capacity expansion.

        Dispatches to either perfect_foresight (all years at once) or
        myopic (year by year) depending on config.master_problem.planning_mode.

        Args:
            years_range: List of years to plan for
            demand: Full demand array (all years)
            hours: Total hours in demand
            num_nodes: Number of nodes

        Returns:
            Tuple of (investments_by_year, retirements_by_year) dictionaries
            or (None, None) if infeasible
        """
        master_cfg = getattr(self.config, 'master_problem', None)
        planning_mode = getattr(master_cfg, 'planning_mode', 'perfect_foresight')

        from esfex.bridge.adapters import master_default_method
        if linear_solver(self.config.solver) is not self.config.solver:
            logger.info(f"Master solver: HiGHS, because the master is a linear program "
                        f"and the configured solver, {self.config.solver.name}, is one "
                        "only the AC formulations of the dispatch take; solver.options "
                        "are not passed to it, master_problem.solver_options are")
        default = master_default_method(self.config)
        if default:
            name, after = (("Gurobi's barrier", "Gurobi's own choice")
                           if "Method" in default else
                           ("HiGHS interior point on the augmented system", "the simplex"))
            logger.info(f"Master LP method: {name}, without crossover (no method is "
                        "set; solver.options or master_problem.solver_options set "
                        f"another); {after} solves a master it does not decide")

        from esfex.bridge.adapters import life_extension_summary
        ends = life_extension_summary(self.master_system, len(years_range))
        kept, gone = ends["extendable"], ends["retiring"]
        if kept["units"]:
            logger.info(f"Life extension: the master may keep {kept['units']} existing "
                        f"unit(s) past their lifetime ({kept['mw']:,.0f} MW)")
        if gone["units"]:
            logger.info(f"Life extension: off for {gone['units']} existing unit(s) that "
                        f"reach their lifetime within the horizon: {gone['mw']:,.0f} MW "
                        f"retire, {gone['mw_first_year']:,.0f} MW of them in the first "
                        "year (life_extension: true on the system or on a unit lets the "
                        "master keep it)")

        self._npv_retirements = []
        self._master_line_losses = {}
        self._master_operation = {}
        self._master_operation_written = set()
        self._master_first_year = int(years_range[0])
        self._plan_budget_investment = {}
        self._plan_re_share = {}
        solve = (self._solve_master_problem_myopic if planning_mode == "myopic"
                 else self._solve_master_problem_foresight)
        result = solve(years_range, demand, hours, num_nodes,
                       ev_demand=ev_demand, total_demand=total_demand)
        if result is not None and len(result) > 2 and result[0] is not None and result[2] is not None:
            self._add_reservoir_caps(result[0], result[2])
        return result

    def _add_reservoir_caps(self, investments_by_year: dict, caps_by_year: dict) -> None:
        """Add the reservoir capacity built up to each year (MWh, summed over
        the ``reservoir_investment_{g}_{n}`` keys of that year and the earlier
        ones) to ``caps_by_year[year]["reservoir"]`` as ``{(g, node): MWh}``,
        for :meth:`_build_config_from_cumulative`. Reservoirs do not retire.
        """
        built: dict[tuple[int, int], float] = {}
        for year in sorted(caps_by_year):
            for key, value in (investments_by_year.get(year) or {}).items():
                gn = _reservoir_investment_key(key)
                if gn is not None:
                    at = (gn[0], self._master_index_node(gn[1]))
                    built[at] = built.get(at, 0.0) + float(value)
            if built and caps_by_year.get(year) is not None:
                caps_by_year[year]["reservoir"] = dict(built)

    def _solve_master_problem_myopic(
        self,
        years_range: list[int],
        demand: np.ndarray,
        hours: int,
        num_nodes: int,
        ev_demand: Optional[np.ndarray] = None,
        total_demand: Optional[np.ndarray] = None,
    ) -> tuple[Optional[dict], Optional[dict]]:
        """
        Solve the master problem year by year (myopic/sequential planning).

        Each year is solved independently using only information available
        at decision time. Previous years' investments are fixed as existing
        capacity. This avoids perfect foresight bias.

        Returns:
            Tuple of (investments_by_year, retirements_by_year) dictionaries
        """
        from esfex.bridge.adapters import MasterProblemAdapter

        logger.debug("=" * 60)
        logger.debug("MYOPIC PLANNING MODE")
        logger.debug(f"Solving {len(years_range)} years sequentially...")
        logger.debug("=" * 60)

        try:
            master_demand = total_demand if total_demand is not None else demand
            num_years = len(years_range)
            start_year = years_range[0]

            # Ensure enough demand data
            hours_needed = num_years * HOURS_STD_YEAR
            if master_demand.shape[0] < hours_needed:
                tiles_needed = (hours_needed + master_demand.shape[0] - 1) // master_demand.shape[0]
                master_demand = np.tile(master_demand, (tiles_needed, 1))[:hours_needed, :]

            # Config values
            temporal = self.config.temporal
            master_cfg = getattr(self.config, 'master_problem', None)
            primary = self.primary_system
            resolution_hours = getattr(temporal, 'resolution_hours', 1)
            hours_per_year_raw = HOURS_STD_YEAR

            first_year_demand = master_demand[:min(hours_per_year_raw, master_demand.shape[0]), :]
            overall_initial_re = self._calculate_initial_re_penetration(first_year_demand)

            # Per-system initial RE and system_node_ranges
            per_system_initial_re = self._calculate_per_system_initial_re(first_year_demand)
            system_node_ranges: list[tuple] = []
            if self._system_node_offsets and len(self._system_node_offsets) > 1:
                sys_names = list(self._system_node_offsets.keys())
                for i, sname in enumerate(sys_names):
                    off = self._system_node_offsets[sname]
                    if i + 1 < len(sys_names):
                        cnt = list(self._system_node_offsets.values())[i + 1] - off
                    else:
                        cnt = num_nodes - off
                    sys_init_re = per_system_initial_re.get(sname, overall_initial_re)
                    # (name, first_bus_1indexed, num_buses, initial_re,
                    # target_re, min_inc, max_inc)
                    system_node_ranges.append((sname, off + 1, cnt, sys_init_re,
                                               *self._system_re_policy(sname)))
                logger.debug(f"Per-system RE: {per_system_initial_re}")
            # Each system's RE path, for the summary table
            self._master_re_ranges = system_node_ranges

            # Achieved RE share per system, for the log
            current_re_per_system: dict[str, float] = {
                rng[0]: rng[3] for rng in system_node_ranges}
            # Renewable generation over demand the year before, per system
            # (one system: "global"), from which the year's growth cap is
            # measured (year 0: the initial share)
            cap_anchor: dict[str, float] = (
                {rng[0]: rng[3] for rng in system_node_ranges}
                if system_node_ranges else {"global": overall_initial_re})
            self._record_plan_limits({}, list(years_range), anchors=cap_anchor)

            # Each year's RE target follows the path between the declared
            # targets (steps clamped to the annual increments), not last
            # year's outcome: a one-year master does not see them ahead.
            # Each system on its own path, to its own targets
            min_inc = getattr(primary, 'min_annual_increment', 0.01)
            max_inc = getattr(primary, 'max_annual_increment', 0.10)
            re_paths = self._re_target_paths(years_range, system_node_ranges,
                                             overall_initial_re)
            self._warn_re_targets_outside_plan(years_range)

            # The representative days (or TSAM periods) and the critical
            # days, chosen once for the horizon: every annual master models
            # the same calendar days with its own year's demand and profiles
            use_tsam = master_cfg.use_tsam if master_cfg else False
            horizon_demand_agg = (aggregate_demand_to_resolution(
                master_demand[:hours_needed], target_hours=resolution_hours)
                if resolution_hours > 1 else master_demand[:hours_needed])
            day_plan = self._master_day_plan(horizon_demand_agg, num_years, resolution_hours)
            tsam = day_plan.tsam

            # Accumulation state
            investments_by_year: dict[int, dict] = {}
            retirements_by_year: dict[int, dict] = {}
            cumulative_caps_by_year: dict[int, dict] = {}
            # Capacity built so far: {"tech" | "bat_tech_power" |
            # "bat_tech_capacity": {(technology key, build year index): per-node array}}
            built: dict[str, dict[tuple[str, int], np.ndarray]] = {
                "tech": {}, "bat_tech_power": {}, "bat_tech_capacity": {}}
            # Electrolyzer power the master built: {key: {year index: MW per node}}
            elz_builds: dict[str, dict[int, list[float]]] = {}
            current_re = overall_initial_re
            # NPV-based retirement: the original units retired by earlier
            # years stay retired; built units are not checked
            npv_retired: list[tuple] = []
            npv_unit_keys = (set(self.master_system.generators)
                             | set(self.master_system.batteries))
            # Annuity streams of the years solved so far, (0-based build
            # year, life, $/year), for the reported yearly cost
            annuity_streams: list[tuple[int, float, float]] = []
            # Money each year (0-based) has spent of its annual budget. A
            # build with a lead_time is chosen in the year it enters service
            # and paid in the years before, planned already: with what they
            # left
            budget = getattr(primary, 'max_annual_investment', 1e9)
            budget_spent: dict[int, float] = {}
            self.myopic_year_costs = {}

            # A resumed run: the loop state where the interrupted run's
            # last completed year left it (written below, after each year)
            plan = getattr(self, "resume_plan", None)
            carried = (plan.state.get("master") if plan is not None
                       and plan.phase == PHASE_MASTER else None)
            first_idx = 0
            if carried:
                if carried.get("day_plan") != _day_plan_digest(day_plan):
                    raise ResumeError([ApiError(
                        "day_plan_changed",
                        "The master's representative days differ from the interrupted "
                        "run's: the remaining years would not plan on the same days",
                        key="master_problem", fix="Start a new run.")])
                investments_by_year = carried["investments_by_year"]
                retirements_by_year = carried["retirements_by_year"]
                cumulative_caps_by_year = carried["cumulative_caps_by_year"]
                built = carried["built"]
                elz_builds = carried["elz_builds"]
                current_re = carried["current_re"]
                current_re_per_system = carried["current_re_per_system"]
                cap_anchor = carried.get("re_cap_anchor") or (
                    dict(current_re_per_system) if system_node_ranges
                    else {"global": current_re})
                npv_retired = list(carried["npv_retired"])
                annuity_streams = list(carried["annuity_streams"])
                budget_spent = dict(carried.get("budget_spent") or {})
                self._plan_budget_investment = dict(
                    carried.get("plan_budget_investment") or {})
                self._plan_re_share = dict(
                    carried.get("plan_re_share") or self._plan_re_share)
                self.myopic_year_costs = carried["myopic_year_costs"]
                self._master_fuel_by_year = carried["master_fuel_by_year"]
                self._npv_retirements = list(carried["npv_retirements"])
                self.master_diagnostics = carried["master_diagnostics"]
                first_idx = len(investments_by_year)
                logger.info(f"Myopic master: years {years_range[0]}-{years_range[first_idx - 1]} "
                            "restored from the checkpoint")

            for y_idx, year in enumerate(years_range):
                if y_idx < first_idx:
                    continue
                logger.debug(f"\n--- Myopic: Year {year} ({y_idx+1}/{num_years}) ---")

                # 1. This year's RE target on the horizon trajectory
                year_targets = {(s + 1, 1): path[y_idx] for s, path in enumerate(re_paths)}
                year_target_re = re_paths[0][y_idx]
                # The maximum increment caps the growth over the renewable
                # share of demand the previous year achieved (year 0: the
                # initial share), in [0, 1]
                share_anchor = [min(max(a, 0.0), 1.0) for a in cap_anchor.values()]
                logger.debug(f"  RE target: {year_target_re:.2%} (achieved last year: "
                             f"{current_re:.2%})")

                # 2. The master system as this year sees it: units aged,
                # earlier years' builds as existing units, limits reduced
                year_system, built_gens, built_bats = self._prepare_system_for_myopic_year(
                    y_idx, built)
                # Fuel storage, routes and electrolyzers earlier years built
                # (#89): existing capacity now, less room to build. Storage
                # and routes never retire; an electrolyzer build retires
                # after its life_time and frees its room, as in perfect
                # foresight.
                fuel_carried = ((getattr(self, "_master_fuel_by_year", None) or {})
                                .get(years_range[y_idx - 1]) if y_idx > 0 else None)
                elz_live, _ = self._myopic_electrolyzers(elz_builds, year_system, y_idx)
                if fuel_carried:
                    fuel_carried = dict(fuel_carried, electrolyzer=elz_live)
                year_system = self._system_with_electrolyzers(year_system, elz_live, elz_live)
                # Built units read their technology's profile
                year_avail_cache = dict(self._availability_cache or {})
                for unit_key, tech_key in built_gens:
                    if tech_key in year_avail_cache:
                        year_avail_cache[unit_key] = year_avail_cache[tech_key]
                for unit_key, bt_key in built_bats:
                    bt_cache_key = battery_technology_availability_key(bt_key)
                    if bt_cache_key in year_avail_cache:
                        year_avail_cache[battery_availability_key(unit_key)] = \
                            year_avail_cache[bt_cache_key]

                # 3. Extract this year's demand
                yr_start_raw = y_idx * hours_per_year_raw
                yr_end_raw = min((y_idx + 1) * hours_per_year_raw, master_demand.shape[0])
                year_demand_raw = master_demand[yr_start_raw:yr_end_raw, :]

                # Aggregate to configured resolution
                if resolution_hours > 1:
                    year_demand_agg = aggregate_demand_to_resolution(
                        year_demand_raw, target_hours=resolution_hours
                    )
                else:
                    year_demand_agg = year_demand_raw

                # 4. TSAM periods: the ones chosen once for the horizon
                tsam_starts_y = [[st + 1 for st in tsam.period_start_hours]] if tsam else []
                tsam_weights_y = [list(tsam.period_weights)] if tsam else []
                tsam_day_period_y = [[k + 1 for k in tsam.day_period]] if tsam else []

                # 5. Stochastic scenarios
                use_stochastic = master_cfg.stochastic if master_cfg else False
                stochastic_scenario_dicts: list[dict] = []
                if use_stochastic:
                    scenarios = getattr(primary, 'stochastic_scenarios', [])
                    if scenarios:
                        total_prob = sum(s.probability for s in scenarios)
                        if abs(total_prob - 1.0) > 1e-6:
                            use_stochastic = False
                        else:
                            for sc in scenarios:
                                sc_dict = {
                                    "name": sc.name,
                                    "probability": sc.probability,
                                    "multipliers": sc.multipliers.model_dump()
                                    if hasattr(sc.multipliers, 'model_dump')
                                    else {},
                                }
                                stochastic_scenario_dicts.append(sc_dict)

                # 6. Create single-year MasterProblem
                master = MasterProblemAdapter(
                    config=self.config,
                    years=[year],
                    base_year=year,
                    demand=year_demand_agg,
                    demand_growth=0.0,  # No growth within single year
                    investment_zones=self._investment_zones(year_demand_agg),
                    discount_rate=getattr(primary, 'discount_rate', 0.05),
                    max_annual_investment=budget,
                    budget_scope=getattr(primary, 'budget_scope', 'investment'),
                    years_before=y_idx,
                    budget_left_before=(None if budget is None else [
                        budget_left(budget, budget_spent.get(y, 0.0)) for y in range(y_idx)]),
                    target_re_penetration=year_target_re,
                    initial_re_penetration=overall_initial_re,
                    min_re_increment=min_inc,
                    max_re_increment=max_inc,
                    system_node_ranges=system_node_ranges,
                    re_target_override=year_targets,
                    re_share_anchor=share_anchor,
                    # Room left on each corridor after earlier years' lines
                    transfer_built=built.get("transfer", {}),
                    # Fuel prices grow from the run's first year, not this one
                    fuel_price_base_year=self._fuel_price_base_year(years_range[0]),
                    temporal_resolution_hours=resolution_hours,
                    investment_resolution_hours=getattr(temporal, 'investment_resolution', HOURS_STD_YEAR),
                    representative_days_per_year=master_cfg.representative_days if master_cfg else 5,
                    min_day_separation=master_cfg.min_day_separation if master_cfg else 5,
                    rep_day_offsets=day_plan.rep_day_offsets,
                    critical_day_offsets=day_plan.critical_day_offsets,
                    rep_day_weights=day_plan.rep_day_weights,
                    storage_firm_hours=day_plan.storage_firm_hours,
                    solver_method=master_cfg.solver_method if master_cfg else "monolithic",
                    benders_max_iterations=master_cfg.benders_max_iterations if master_cfg else 50,
                    benders_tolerance=master_cfg.benders_tolerance if master_cfg else 1e-4,
                    benders_processes=master_cfg.benders_processes if master_cfg else 0,
                    use_tsam=use_tsam,
                    tsam_period_start_hours=tsam_starts_y,
                    tsam_period_weights=tsam_weights_y,
                    tsam_day_period=tsam_day_period_y,
                    tsam_inter_period_linking=(
                        master_cfg.tsam_inter_period_linking if master_cfg else True
                    ),
                    tsam_critical_periods=tsam.critical_periods if tsam else None,
                    use_stochastic=use_stochastic,
                    stochastic_scenarios=stochastic_scenario_dicts,
                    config_path=str(self.config_path) if self.config_path else None,
                    availability_cache=year_avail_cache,
                    inflow_cache=getattr(self, "_inflow_cache", None),
                    date_start=self._data_start().strftime("%d/%m/%Y %H:%M"),
                    # This year's block of multi-year profiles (horizon hour
                    # y_idx × 8760, wrapping around), as in the dispatch
                    profile_start_hour=y_idx * hours_per_year_raw,
                    system_config=year_system,
                    primary_energy=self._master_fuel_kwargs(
                        year_system, year,
                        cumulative=fuel_carried and {k: fuel_carried.get(k, {})
                                                     for k in ("storage", "transport")}),
                    retired_units=list(npv_retired),
                    npv_unit_keys=npv_unit_keys,
                    # The NPV covers the unit's years up to the horizon end
                    npv_horizon_end=years_range[-1],
                    debug_lp_dir=self._benders_debug_lp_dir(),
                )

                # 7. Solve
                master.build_model(use_representative_days=True)
                status = master.solve()

                if status != 1:
                    # Later years build on this one: without its plan they
                    # would plan from a stale fleet, so the run stops
                    self._report_myopic_failure(master, year, years_range[:y_idx])
                    return None, None, None, None

                self._record_master_diagnostics(master, f"Master {year}")
                self._record_master_operation(master, [year])
                result = master.get_solution_values()
                if isinstance(getattr(master, "loss_totals", None), dict):
                    self._master_line_losses[year] = sum_line_losses([master.loss_totals])
                    log_line_losses("Master problem", self._master_line_losses[year])
                self._report_myopic_year_cost(year, y_idx, result, annuity_streams)
                # The model's year 1 is this one, its year 0 the one before
                for y, money in result.get("budget_spent", {}).items():
                    budget_spent[y_idx + y - 1] = budget_spent.get(y_idx + y - 1, 0.0) + money
                self._record_plan_limits(result, list(years_range), first=y_idx)
                self._store_master_fuel(master, result, [year], carried=fuel_carried)
                for r in self._record_npv_retirements(master, year):
                    npv_retired.append((r["kind"], r["key"], r["bus"]))
                to_caps = getattr(master, "fuel_capacities_by_year", None)
                year_elz = ((to_caps(result) if to_caps is not None else {})
                            .get(1, {}).get("electrolyzer", {}))
                for key, per_node in year_elz.items():
                    elz_builds.setdefault(key, {})[y_idx] = list(per_node)
                solution = result.get('solution', {})
                year_data = solution.get(year, {})

                # 8. Extract investments (all of them: the later years
                # inherit exactly what this year's dispatch ran with)
                year_inv = master_year_builds(year_data)

                investments_by_year[year] = year_inv

                # 9. Extract retirements (of the original units; the built
                # ones retire at their technology's lifetime)
                n_gen0 = len(self.master_system.generators)
                year_ret: dict[str, float] = {}
                gen_life_ext = result.get('gen_life_extension', {})
                if 1 in gen_life_ext:  # year_idx=1 for single year
                    for gen_idx, node_values in gen_life_ext[1].items():
                        if int(gen_idx) > n_gen0:
                            continue
                        py_idx = int(gen_idx) - 1
                        retired = self._retired_share(py_idx, node_values, year)
                        if retired > 0.01:
                            year_ret[f'gen_{py_idx}'] = retired
                retirements_by_year[year] = year_ret

                # 10. Capacity in service this year, for the dispatch
                cumulative_caps_by_year[year] = self._myopic_year_caps(
                    result, built_gens, built_bats, built, y_idx)

                # 11. Accumulate investments for next year
                self._accumulate_myopic_investments(year_inv, y_idx, built)

                # 12. Achieved RE share (global + per system), for the log,
                # and the renewable share of demand next year's cap starts from
                re_pen = np.atleast_1d(result.get('re_penetration_by_year', []))
                current_re = float(re_pen[0]) if re_pen.size else year_target_re
                for sname, re_vals in result.get('re_penetration_by_system', {}).items():
                    re_vals = np.atleast_1d(re_vals)
                    if sname in current_re_per_system and re_vals.size:
                        current_re_per_system[sname] = float(re_vals[0])
                for sname, vals in result.get('re_demand_share_by_system', {}).items():
                    vals = np.atleast_1d(vals)
                    if sname in cap_anchor and vals.size:
                        cap_anchor[sname] = float(vals[0])

                total_year_inv = sum(year_inv.values())
                re_sys_str = ""
                if current_re_per_system:
                    re_sys_str = " (per system: " + ", ".join(
                        f"{s}={v:.1%}" for s, v in current_re_per_system.items()) + ")"
                logger.debug(
                    f"  Year {year}: {len(year_inv)} investments "
                    f"({total_year_inv:.0f} MW total), "
                    f"{len(year_ret)} retirements, "
                    f"RE achieved: {current_re:.2%}{re_sys_str}"
                )

                # 13. Checkpoint: what the next year starts from, with the
                # year's master operation in the file (a resume keeps it)
                self._write_master_operation(getattr(self, "_hdf5_path", None))
                last = y_idx + 1 == num_years
                self._write_checkpoint(
                    PHASE_MASTER, None if last else years_range[y_idx + 1],
                    master_year=year, master_state={
                        "day_plan": _day_plan_digest(day_plan),
                        "investments_by_year": investments_by_year,
                        "retirements_by_year": retirements_by_year,
                        "cumulative_caps_by_year": cumulative_caps_by_year,
                        "built": built, "elz_builds": elz_builds,
                        "current_re": current_re,
                        "current_re_per_system": current_re_per_system,
                        "re_cap_anchor": cap_anchor,
                        "npv_retired": npv_retired, "annuity_streams": annuity_streams,
                        "budget_spent": budget_spent,
                        "plan_budget_investment": self._plan_budget_investment,
                        "plan_re_share": self._plan_re_share,
                        "myopic_year_costs": self.myopic_year_costs,
                        "master_fuel_by_year": getattr(self, "_master_fuel_by_year", None) or {},
                        "npv_retirements": self._npv_retirements,
                        "master_diagnostics": self.master_diagnostics,
                    })

            # Summary
            total_inv = sum(len(v) for v in investments_by_year.values())
            total_ret = sum(len(v) for v in retirements_by_year.values())
            logger.debug(
                f"\nMyopic planning complete: {total_inv} investments, "
                f"{total_ret} retirements across {num_years} years"
            )
            if self.myopic_year_costs:
                logger.info(
                    "Myopic plan cost, sum of the yearly costs with the earlier "
                    "builds' annuities (undiscounted): $%s",
                    f"{sum(c['total'] for c in self.myopic_year_costs.values()):,.0f}")

            # Each year's RE target, as its master had it
            re_targets_by_year = dispatch_re_targets(years_range, re_paths)

            return investments_by_year, retirements_by_year, cumulative_caps_by_year, re_targets_by_year

        except ResumeError:
            raise
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            logger.error(f"Myopic master problem failed: {e}\n{tb}")
            console.print(f"[bold red]Myopic master problem error:[/bold red] {e}")
            console.print(f"[dim]{tb}[/dim]")
            return None, None, None, None

    def _rep_day_dates(self, offsets: Iterable[int], resolution_hours: int) -> str:
        """Calendar dates ("15 Jan") of master steps *offsets* within a year,
        on the data's calendar (``date_start``, Feb 29 skipped)."""
        steps = HOURS_STD_YEAR // max(1, resolution_hours)
        index = model_time_index(self._data_start(), steps, resolution_hours)
        return ", ".join(index[int(o) % steps].strftime("%d %b") for o in offsets)

    def _master_re_profiles(self, resolution_hours: int,
                            transform=None) -> list[tuple[str, np.ndarray, np.ndarray]]:
        """The distinct availability profiles of the renewable generators
        and candidate technologies the master uses (the run's preloaded
        profiles, ``_availability_cache``), at the master's resolution, as
        ``(label, profile [steps × nodes], series)``. *series* is the mean
        over the nodes where the units sharing the profile have capacity
        (``rated_power`` / ``invest_max_power`` > 0; all nodes if none).
        Units with the same profile (same file or same values) share one
        entry, labelled with their keys. *transform*, when given, maps each
        profile to the one returned (and its series); it must treat every
        column alike (``columnwise``)."""
        return [entry[:3] for entry in
                self._master_re_profiles_with_capacity(resolution_hours, transform)]

    def _master_re_profiles_with_capacity(
            self, resolution_hours: int,
            transform=None) -> list[tuple[str, np.ndarray, np.ndarray, float]]:
        """``_master_re_profiles`` with, for each profile, the renewable
        capacity behind it (MW): the rated power of the existing units plus
        the investment limit of the candidate technologies sharing it, over
        all nodes. It weighs the profile in the renewable supply of the
        critical days (``master_critical_days``)."""
        cache = self._availability_cache or {}
        groups: dict[bytes, list] = {}
        units = [(k, g.rated_power) for k, g in self.primary_system.generators.items()
                 if g.type == "Renewable"]
        units += [(k, t.invest_max_power) for k, t in self.primary_system.technologies.items()
                  if t.type == "Renewable"]
        for key, cap in units:
            avail = cache.get(key)
            if avail is None or len(avail) == 0:
                continue
            avail = np.asarray(avail, dtype=float)
            if avail.ndim == 1:
                avail = avail[:, None]
            if resolution_hours > 1:
                avail = aggregate_to_resolution(avail, target_hours=resolution_hours)
            cap = np.asarray(cap or [], dtype=float)
            mask = np.zeros(avail.shape[1], dtype=bool)
            if len(cap) == avail.shape[1]:
                mask = cap > 0
            # One column for every node is hashed (and kept) as that column
            col = uniform_column(avail)
            if col is None or avail.shape[1] == 1:
                avail = values = np.ascontiguousarray(avail)
            else:
                values = np.ascontiguousarray(col)
            digest = hashlib.blake2b(memoryview(values).cast("B"),
                                     person=str(avail.shape).encode()[:16]).digest()
            entry = groups.setdefault(digest,
                                      [[], avail, np.zeros(avail.shape[1], dtype=bool), 0.0])
            entry[0].append(key)
            entry[2] |= mask
            entry[3] += float(np.clip(cap, 0.0, None).sum())
        out = []
        for keys, avail, mask, capacity in groups.values():
            label = ", ".join(keys[:3]) + (f" (+{len(keys) - 3})" if len(keys) > 3 else "")
            weights = (mask if mask.any() else np.ones_like(mask)).astype(float)
            if transform is not None:
                avail = columnwise(avail, transform)
            col = uniform_column(avail)
            if col is None or avail.shape[1] == 1:
                series = avail @ (weights / weights.sum())
            else:
                series = np.array(col[:, 0])
            out.append((label, avail, series, capacity))
        return out

    def _log_rep_day_ratios(self, kind: str, demand_agg: np.ndarray, num_years: int,
                            offsets: list[int], resolution_hours: int, profiles: list,
                            weights: Optional[list[float]] = None,
                            warn: bool = True) -> list[float]:
        """Log, per series, the representative days' (or TSAM periods')
        mean over the annual mean, for the demand and each renewable profile
        (``master_rep_day_ratios``): how far the master's year is from the
        real one. Warns (when *warn*) when one is off by more than 10 %,
        advising more representative days or TSAM. Returns the ratios
        (demand first)."""
        from esfex.bridge.adapters import master_rep_day_ratios
        ratios = master_rep_day_ratios(demand_agg, num_years, offsets, resolution_hours,
                                       [s for _, _, s in profiles], weights)
        names = ["demand"] + [label for label, _, _ in profiles]
        text = ", ".join(f"{n} {r:.3f}" for n, r in zip(names, ratios) if np.isfinite(r))
        logger.info("%s mean / annual mean: %s", kind, text)
        off = [n for n, r in zip(names, ratios) if np.isfinite(r) and abs(r - 1.0) > 0.10]
        if off and warn:
            logger.warning(
                "%s misrepresent the year by more than 10 %% for: %s. The master "
                "sees more or less energy than the year has; use more representative "
                "days (master_problem.representative_days) or TSAM (use_tsam).",
                kind, ", ".join(off))
        return ratios

    def _log_tsam_rescaling(self, demand_agg: np.ndarray, num_years: int, tsam,
                            resolution_hours: int) -> None:
        """Log what the master's TSAM periods (critical days included) give
        each series once the renewable profiles are rescaled to each year's
        energy (``rescale_profile_periods``, as ``MasterProblemAdapter``
        rescales the master's profiles): the periods' weighted mean of the
        horizon-mean series over the annual mean of the original one. The
        residual is ~0 unless the cap at full availability stopped a profile
        (said which); the demand is not rescaled. Warns, advising more TSAM
        periods, when a series is still off by more than 10 %."""
        from esfex.models.tsam import rescale_profile_periods

        res = max(1, resolution_hours)
        steps, period = HOURS_STD_YEAR // res, 24 // res
        n_years = max(1, num_years)
        starts = list(tsam.period_start_hours)
        weights = np.asarray(tsam.period_weights, dtype=float)
        years = [(y * steps, starts, list(weights)) for y in range(n_years)]

        def horizon_mean(x: np.ndarray) -> np.ndarray:
            return np.mean([_profile_year_block(np.asarray(x, dtype=float), y, steps)
                            for y in range(n_years)], axis=0)

        def ratio(on_periods: np.ndarray, reference: np.ndarray) -> float:
            annual = float(horizon_mean(reference).mean())
            if annual <= 1e-12:
                return float("nan")
            mean = horizon_mean(on_periods)
            days = np.array([mean[s:s + period].mean() for s in starts])
            return float(weights @ days / weights.sum() / annual)

        total = np.asarray(demand_agg, dtype=float).sum(axis=1)
        names, ratios = ["demand"], [ratio(total, total)]
        rescaled = self._master_re_profiles(res, transform=lambda avail: (
            rescale_profile_periods(avail, years, period, steps, tsam.critical_periods)[0]))
        for (label, _, before), (_, _, after) in zip(self._master_re_profiles(res), rescaled):
            names.append(label)
            ratios.append(ratio(after, before))
        logger.info("TSAM periods with the renewable profiles rescaled to the year's energy, "
                    "mean / annual mean: %s", ", ".join(
                        f"{n} {r:.3f}" for n, r in zip(names, ratios) if np.isfinite(r)))
        capped = [f"{n} {r:.3f}" for n, r in zip(names[1:], ratios[1:])
                  if np.isfinite(r) and r < 1.0 - 1e-3]
        if capped:
            logger.info("The cap at full availability kept the TSAM periods short of the "
                        "year's energy for: %s", ", ".join(capped))
        off = [n for n, r in zip(names, ratios) if np.isfinite(r) and abs(r - 1.0) > 0.10]
        if off:
            logger.warning(
                "TSAM periods misrepresent the year by more than 10 %% for: %s, after "
                "rescaling the renewable profiles to the year's energy (the demand is "
                "not rescaled; a profile at full availability on the periods cannot "
                "rise further). Use more TSAM periods (master_problem.tsam_num_periods).",
                ", ".join(off))

    def _master_rep_day_offsets(self, demand_agg: np.ndarray, num_years: int,
                                resolution_hours: int) -> list[int]:
        """The representative days every master of this run models, as
        steps within a year (0-based): chosen ONCE, from the horizon-mean
        demand and the renewable profiles (``master_rep_day_offsets``: the
        peak day, then days that give the year's mean demand and mean
        availability of each profile), so each year differs from the others
        only by its demand (and its block of multi-year profiles), never by
        the weather sample. Logged with their dates and their bias per
        profile."""
        from esfex.bridge.adapters import master_rep_day_offsets
        master_cfg = getattr(self.config, 'master_problem', None)
        profiles = self._master_re_profiles(resolution_hours)
        offsets = master_rep_day_offsets(
            demand_agg, num_years,
            master_cfg.representative_days if master_cfg else 5,
            master_cfg.min_day_separation if master_cfg else 5,
            resolution_hours, [s for _, _, s in profiles])
        logger.info("Representative days, the same for every planning year: %s",
                    self._rep_day_dates(offsets, resolution_hours))
        self._log_rep_day_ratios("Representative days", demand_agg, num_years, offsets,
                                 resolution_hours, profiles)
        return offsets

    def _master_tsam_periods(self, demand_agg: np.ndarray, num_years: int,
                             resolution_hours: int):
        """TSAM periods every master of this run models, chosen ONCE: the
        clustering (``compute_tsam_periods``) of the horizon-mean demand and
        the availability of the renewable generators and candidate
        technologies (``_master_re_profiles``; the mean over the years of
        each step, each year's block as the dispatch reads it,
        ``_profile_year_block``). Start steps are 0-based within a year.
        Logged with their dates and their bias per profile before the
        renewable profiles are rescaled to the year's energy (the bias
        that remains is logged by ``_log_tsam_rescaling``)."""
        from esfex.models.tsam import compute_tsam_periods

        master_cfg = getattr(self.config, 'master_problem', None)
        steps = HOURS_STD_YEAR // max(1, resolution_hours)
        n_years = max(1, num_years)

        def horizon_mean(arr: np.ndarray) -> np.ndarray:
            return np.mean([_profile_year_block(arr, y, steps) for y in range(n_years)],
                           axis=0)

        profiles = self._master_re_profiles(resolution_hours)
        availability = {label: horizon_mean(avail) for label, avail, _ in profiles}
        result = compute_tsam_periods(
            demand=horizon_mean(demand_agg),
            num_periods=master_cfg.tsam_num_periods if master_cfg else 10,
            method=master_cfg.tsam_method if master_cfg else "kmedoids",
            period_length_hours=24 // resolution_hours,
            availability=availability or None,
        )
        logger.info("TSAM periods, the same for every planning year: %s",
                    self._rep_day_dates(result.period_start_hours, resolution_hours))
        self._log_rep_day_ratios("TSAM periods (before rescaling the renewable profiles)",
                                 demand_agg, num_years, list(result.period_start_hours),
                                 resolution_hours, profiles, list(result.period_weights),
                                 warn=False)
        return result

    def _master_day_plan(self, demand_agg: np.ndarray, num_years: int,
                         resolution_hours: int) -> MasterDayPlan:
        """The days every master of this run models, chosen ONCE: the
        representative days (``_master_rep_day_offsets``) or TSAM periods
        (``_master_tsam_periods``), plus ``master_problem.critical_days``
        critical days, the days of the horizon with the largest net load
        (``master_critical_days``: horizon-mean demand against the renewable
        profiles weighted by the capacity behind each). Each critical day
        stands for the days of the year that are more like it than like any
        other modelled day, itself included (``master_nearest_days``). The
        representative days share the rest, reweighted so the year keeps
        their demand and renewable energy (``master_day_weights``); with
        TSAM those days leave their clusters instead
        (``with_critical_days``), so every TSAM weight stays the period's
        count of days in the year, the days the master's seasonal storage
        runs through (the renewable profiles are then rescaled to the
        year's energy). Also the storage firm hours of the adequacy
        constraint: ``master_problem.storage_firm_hours`` or the longest
        stretch without solar on the critical days. Logged with their
        dates."""
        from esfex.bridge.adapters import (
            master_critical_days,
            master_day_weights,
            master_nearest_days,
        )
        from esfex.models.tsam import with_critical_days

        master_cfg = getattr(self.config, 'master_problem', None)
        use_tsam = master_cfg.use_tsam if master_cfg else False
        tsam = rep_offsets = None
        if use_tsam:
            tsam = self._master_tsam_periods(demand_agg, num_years, resolution_hours)
            base = list(tsam.period_start_hours)
        else:
            rep_offsets = self._master_rep_day_offsets(demand_agg, num_years, resolution_hours)
            base = rep_offsets

        profiles = self._master_re_profiles_with_capacity(resolution_hours)
        series = [s for _, _, s, _ in profiles]
        capacities = [c for _, _, _, c in profiles]
        critical, firm_hours = master_critical_days(
            demand_agg, num_years, master_cfg.critical_days if master_cfg else 3,
            master_cfg.min_day_separation if master_cfg else 5, resolution_hours,
            series, capacities, exclude=base)
        weights: list[float] = []
        if critical and tsam is not None:
            nearest = master_nearest_days(demand_agg, num_years, base + critical,
                                          resolution_hours, series, capacities)
            tsam = with_critical_days(tsam, critical, 24 // max(1, resolution_hours),
                                      nearest=nearest or None)
            weights = list(tsam.period_weights)
        elif critical:
            weights = master_day_weights(demand_agg, num_years, base, critical,
                                         resolution_hours, series, capacities=capacities)
        if critical:
            logger.info("Critical days (lowest renewable supply against demand), the same "
                        "for every planning year, with the days of the year each stands "
                        "for (itself and the days most like it): %s",
                        ", ".join(
                            f"{self._rep_day_dates([day], resolution_hours)} ({days:g})"
                            for day, days in zip(critical, weights[len(base):])))
            self._log_rep_day_ratios(
                "TSAM periods with critical days (before rescaling the renewable "
                "profiles)" if use_tsam else "Representative and critical days",
                demand_agg, num_years, base + critical, resolution_hours,
                [p[:3] for p in profiles], weights, warn=not use_tsam)
        configured = master_cfg.storage_firm_hours if master_cfg else None
        if configured:
            firm_hours = float(configured)
        if getattr(self.primary_system, "planning_reserve", False):
            logger.info("Storage firm hours in the capacity adequacy: %.1f h (%s); a battery "
                        "counts min(power, usable energy / %.1f h)", firm_hours,
                        "configured" if configured else "longest stretch without solar on "
                        "the critical days", firm_hours)

        if tsam is not None:
            weights = []
            # The masters rescale the renewable profiles on the TSAM periods
            # to each year's energy (MasterProblemAdapter._tsam_energy_matched)
            self._log_tsam_rescaling(demand_agg, num_years, tsam, resolution_hours)
        return MasterDayPlan(rep_day_offsets=rep_offsets, critical_day_offsets=(
            [] if use_tsam else critical), rep_day_weights=weights,
            storage_firm_hours=firm_hours, tsam=tsam)

    def _benders_debug_lp_dir(self) -> Optional[str]:
        """The run's ``logs`` folder when ``ESFEX_BENDERS_DEBUG_LP=1``: Benders
        writes the master and subproblem LPs that fail there. None (no LP
        written) otherwise."""
        if os.environ.get("ESFEX_BENDERS_DEBUG_LP") != "1":
            return None
        lp_dir = self.output_dir / "logs"
        lp_dir.mkdir(parents=True, exist_ok=True)
        return str(lp_dir)

    def _master_debug_lp_path(self) -> Optional[Path]:
        """``<output>/logs/master_problem_debug.lp`` when
        ``ESFEX_MASTER_DEBUG_LP=1``: the perfect-foresight monolithic master
        is written there before it is solved, and again once solved where
        its quadratic line losses took several solves. None (no LP written)
        otherwise."""
        if os.environ.get("ESFEX_MASTER_DEBUG_LP") != "1":
            return None
        lp_dir = self.output_dir / "logs"
        lp_dir.mkdir(parents=True, exist_ok=True)
        return lp_dir / "master_problem_debug.lp"

    def _report_myopic_year_cost(self, year: int, y_idx: int, result: dict,
                                 streams: list) -> None:
        """Log myopic year *year*'s cost comparable with a perfect-foresight
        year and keep it in ``myopic_year_costs[year]``: its master's
        objective, which charges only the annuities of what this year builds,
        plus the annuities this year pays on what earlier years built
        (``earlier_build_annuities``). Reporting only: the optimisation is
        unchanged. Then adds this year's annuity streams to *streams*."""
        objective = result.get("objective")
        if objective is not None:
            earlier = earlier_build_annuities(streams, y_idx)
            self.myopic_year_costs[year] = {
                "objective": float(objective), "earlier_annuities": earlier,
                "total": float(objective) + earlier}
            logger.info(
                f"Myopic year {year}: master objective ${objective:,.0f} + "
                f"${earlier:,.0f} annuities of capacity built in earlier years "
                f"= ${objective + earlier:,.0f}")
        # One-year master: its builds are of year index 1
        streams.extend((y_idx, life, annuity)
                       for _, life, annuity in result.get("annuity_streams", []))

    @staticmethod
    def _report_myopic_failure(master, year: int, solved_years: list[int]) -> None:
        """Log why a myopic run stops at *year*: the master's termination
        status, the years already planned and, for an infeasible master,
        the constraints that cannot hold together (when the solver can
        compute them)."""
        status = getattr(master, "_last_status", "") or "unknown status"
        done = (f"years {solved_years[0]}-{solved_years[-1]} were planned"
                if solved_years else "no year was planned")
        lines = [
            f"Myopic year {year}: the master problem is not optimal ({status}). "
            f"Each year plans from the fleet the years before it built, so the "
            f"run stops here ({done}); no dispatch is run on a partial plan."]
        conflict = master.conflict() if "INFEASIBLE" in status.upper() else []
        if conflict:
            lines.append("Constraints that cannot hold together:")
            lines.extend(f"  {c}" for c in conflict)
        elif "INFEASIBLE" in status.upper():
            lines.append(
                "The RE target, budget and capacity adequacy are priced, so a hard "
                "limit cannot be met: check the investment limits, the life-extension "
                "and retirement settings and the custom constraints (the solver "
                "reported no infeasible subsystem).")
        logger.error("\n".join(lines))

    def _prepare_system_for_myopic_year(
        self,
        y_idx: int,
        built: dict[str, dict[tuple[str, int], np.ndarray]],
    ) -> tuple[SystemConfig, list[tuple[str, str]], list[tuple[str, str]]]:
        """The merged master system as myopic year *y_idx* sees it.

        Starts from ``self.master_system`` (node-level, keys
        ``{system}__{key}`` in a multi-system run):

        * existing generators and batteries are *y_idx* years older;
        * capacity built in earlier years (*built*, see
          :meth:`_accumulate_myopic_investments`) becomes existing units with
          their technology's parameters (:func:`technology_unit_fields`), at
          the nodes where it was built, one unit per technology and build
          year, aged from the build year with the technology's degradation
          and retired at its lifetime, as perfect foresight counts its
          investments. On a bus-level master (a system with buses: one node,
          or development zones) each bus with capacity gets its own unit,
          pinned to that bus (``bus_id_per_node``); the adapter would place a
          node-level unit at the node's first bus;
        * each technology's ``invest_max`` is reduced by what was built and
          is still in service (a build that retires frees its room, as in
          perfect foresight);
        * transmission built so far is existing capacity on its corridor's
          lines (:func:`add_corridor_builds`); the master takes it off the
          corridor's ``transference_invest_max`` (``transfer_built``).

        Returns:
            ``(system, built_gens, built_bats)``: the year's system and the
            ``(unit key, technology key)`` of the built units it holds, in
            the order they follow the original units.
        """
        from esfex.config.schema import BatteryConfig, GeneratorConfig

        base = self.master_system
        sys = base.model_copy(deep=True)
        n = base.num_nodes

        for gen in sys.generators.values():
            gen.initial_age = [age + y_idx for age in gen.initial_age]
        for bat in sys.batteries.values():
            bat.initial_age = [age + y_idx for age in bat.initial_age]

        def rep(arr, default=0.0):
            return _per_node_list(arr, n, default)

        def _reduce(limits, used):
            return [remaining_limit(lim, used[i]) for i, lim in enumerate(rep(limits))]

        # *built* arrays are per master bus: one per node on a node-level
        # master, the system's buses otherwise
        from esfex.bridge.converters import node_bus_mapping_required
        buses = base.buses if node_bus_mapping_required(base.buses, n) else []

        def per_node(arr):
            if not buses:
                return arr
            out = np.zeros(n)
            for b, bus in enumerate(buses[:len(arr)]):
                out[bus.parent_node] += arr[b]
            return out

        def pieces(*arrays):
            """``(key suffix, bus_id_per_node, per-node arrays)`` of each unit
            to build from per-master-bus *arrays*."""
            if not buses:
                yield "", None, arrays
                return
            for b, bus in enumerate(buses):
                if any(b < len(a) and a[b] > 0 for a in arrays):
                    node_arrays = []
                    for a in arrays:
                        na = np.zeros(n)
                        na[bus.parent_node] = a[b] if b < len(a) else 0.0
                        node_arrays.append(na)
                    yield f"__{bus.bus_id}", {bus.parent_node: bus.bus_id}, node_arrays

        built_gens: list[tuple[str, str]] = []
        used: dict[str, np.ndarray] = {}
        for (tech_key, build_y), power in sorted(built["tech"].items(), key=lambda kv: kv[0][1]):
            tech = base.technologies.get(tech_key)
            if tech is None:
                continue
            age = y_idx - build_y
            if age >= tech.lifetime or not np.any(power > 0):
                continue
            # Only builds in service hold room under the limit
            used[tech_key] = used.get(tech_key, np.zeros(n)) + per_node(power)
            for suffix, bus_ids, (node_power,) in pieces(power):
                unit_key = f"{tech_key}__built_y{build_y + 1}{suffix}"
                fields = technology_unit_fields(tech, rep)
                fields.update(
                    name=f"{tech.name} (built in year {build_y + 1})",
                    technology=tech_key,
                    rated_power=[float(p) for p in node_power],
                    life_time=[tech.lifetime] * n,
                    initial_age=[age] * n,
                    degradation_rate=rep(tech.degradation_rate),
                    # Life extension is priced like a new build
                    invest_cost=rep(tech.invest_cost),
                    decommissioning_cost=rep(tech.decommissioning_cost),
                    bus_id_per_node=bus_ids,
                )
                sys.generators[unit_key] = GeneratorConfig(**fields)
                built_gens.append((unit_key, tech_key))
        for tech_key, total in used.items():
            tech = sys.technologies[tech_key]
            tech.invest_max_power = _reduce(tech.invest_max_power, total)

        built_bats: list[tuple[str, str]] = []
        used_pow: dict[str, np.ndarray] = {}
        used_cap: dict[str, np.ndarray] = {}
        bat_keys = sorted(set(built["bat_tech_power"]) | set(built["bat_tech_capacity"]),
                          key=lambda k: k[1])
        for bt_key, build_y in bat_keys:
            bat_tech = base.battery_technologies.get(bt_key)
            if bat_tech is None:
                continue
            n_master = len(buses) or n
            power = built["bat_tech_power"].get((bt_key, build_y), np.zeros(n_master))
            energy = built["bat_tech_capacity"].get((bt_key, build_y), np.zeros(n_master))
            age = y_idx - build_y
            if age >= bat_tech.lifetime or not (np.any(power > 0) or np.any(energy > 0)):
                continue
            used_pow[bt_key] = used_pow.get(bt_key, np.zeros(n)) + per_node(power)
            used_cap[bt_key] = used_cap.get(bt_key, np.zeros(n)) + per_node(energy)
            for suffix, bus_ids, (node_power, node_energy) in pieces(power, energy):
                unit_key = f"{bt_key}__built_y{build_y + 1}{suffix}"
                fields = battery_technology_unit_fields(bat_tech, rep)
                fields.pop("_type")
                pow_list = [float(p) for p in node_power]
                zeros = [0.0] * n
                fields.update(
                    name=f"{bat_tech.name} (built in year {build_y + 1})",
                    technology=bt_key,
                    capacity=[float(e) for e in node_energy],
                    MaxChargePower=pow_list,
                    MaxDischargePower=pow_list,
                    rated_power=pow_list,
                    life_time=[bat_tech.lifetime] * n,
                    initial_age=[age] * n,
                    # Degraded from its build year, as perfect foresight
                    # degrades a battery technology's builds
                    degradation_rate=rep(bat_tech.degradation_rate),
                    # Life extension is priced like a new build
                    invest_cost=rep(bat_tech.invest_cost_power),
                    invest_max_power=zeros,
                    decommissioning_cost=rep(bat_tech.decommissioning_cost),
                    bus_id_per_node=bus_ids,
                )
                sys.batteries[unit_key] = BatteryConfig(**fields)
                built_bats.append((unit_key, bt_key))
        for bt_key in used_pow:
            bat_tech = sys.battery_technologies[bt_key]
            bat_tech.invest_max_power = _reduce(bat_tech.invest_max_power, used_pow[bt_key])
            bat_tech.invest_max_capacity = _reduce(bat_tech.invest_max_capacity, used_cap[bt_key])

        # Converter capacity built so far is existing capacity; the limit
        # holds for the whole horizon
        for (kind, idx), mw in built.get("converter", {}).items():
            convs = getattr(sys, f"{kind}_converters", None) or []
            if idx < len(convs):
                convs[idx].rated_power_mva += mw
                convs[idx].invest_max_power = remaining_limit(convs[idx].invest_max_power, mw)

        # Reservoir capacity built so far, likewise (MWh, at its node)
        gens = list(sys.generators.values())
        for (g, loc), mwh in built.get("reservoir", {}).items():
            node = self._master_index_node(loc)
            if g < len(gens) and 0 <= node < n:
                gen = gens[g]
                cap = _pad_zeros(gen.reservoir_capacity, n)
                lim = _pad_zeros(gen.reservoir_invest_max, n)
                cap[node] += mwh
                lim[node] = remaining_limit(lim[node], mwh)
                gen.reservoir_capacity, gen.reservoir_invest_max = cap, lim

        # Transmission built so far, likewise: existing capacity on its
        # corridor's lines (lines do not retire); the master takes it off
        # the corridor's transference_invest_max (``transfer_built``)
        add_corridor_builds(sys, built.get("transfer", {}))

        return sys, built_gens, built_bats

    def _myopic_year_caps(
        self,
        result: dict,
        built_gens: list[tuple[str, str]],
        built_bats: list[tuple[str, str]],
        built: Optional[dict] = None,
        y_idx: int = 0,
    ) -> dict[str, dict]:
        """Capacity in service in a one-year myopic master, for the dispatch.

        Same layout as the perfect-foresight ``cumulative_capacities_by_year``
        entries (read by :meth:`_build_config_from_cumulative`): the original
        units under ``gen`` / ``bat`` / ``bat_power``, and per technology the
        capacity built this year plus what is left (degraded, not yet
        retired) of the units built from it in earlier years. With *built*
        (the earlier years' builds, see :meth:`_accumulate_myopic_investments`)
        and the year index *y_idx*, ``bat_tech_power_rated`` holds the same
        battery power undegraded, for its fixed O&M.
        """
        n_gen0 = len(self.master_system.generators)
        n_bat0 = len(self.master_system.batteries)
        tech_idx = {k: i + 1 for i, k in enumerate(self.master_system.technologies)}
        bt_idx = {k: i + 1 for i, k in enumerate(self.master_system.battery_technologies)}

        def _year(name):
            return result.get(name, {}).get(1, {})

        def _arrays(name):
            return {k: np.array(v, dtype=float) for k, v in _year(name).items()}

        cumul_gen = _year('cumulative_gen_capacity')
        cumul_bat = _year('cumulative_bat_capacity')
        cumul_bat_pow = _year('cumulative_bat_power')
        caps = {
            'gen': {g: v for g, v in cumul_gen.items() if int(g) <= n_gen0},
            'bat': {b: v for b, v in cumul_bat.items() if int(b) <= n_bat0},
            'bat_power': {b: v for b, v in cumul_bat_pow.items() if int(b) <= n_bat0},
            'tech': _arrays('cumulative_tech_capacity'),
            'bat_tech_power': _arrays('cumulative_bat_tech_power'),
            'bat_tech_capacity': _arrays('cumulative_bat_tech_capacity'),
        }

        def _add(target, t_jl, values):
            if values is None:
                return
            values = np.array(values, dtype=float)
            target[t_jl] = target[t_jl] + values if t_jl in target else values

        for g, (_, tech_key) in enumerate(built_gens, start=n_gen0 + 1):
            _add(caps['tech'], tech_idx[tech_key], cumul_gen.get(g))
        for b, (_, bt_key) in enumerate(built_bats, start=n_bat0 + 1):
            _add(caps['bat_tech_power'], bt_idx[bt_key], cumul_bat_pow.get(b))
            _add(caps['bat_tech_capacity'], bt_idx[bt_key], cumul_bat.get(b))
        if built is not None:
            # This year's builds (build year y_idx) and the earlier ones
            builds = {y_idx: _year('bat_tech_power_investment')}
            for (bt_key, build_y), mw in built["bat_tech_power"].items():
                if bt_key in bt_idx:
                    by = builds.setdefault(build_y, {})
                    _add(by, bt_idx[bt_key], mw)
            caps['bat_tech_power_rated'] = rated_bat_tech_power(
                builds, y_idx,
                [bt.lifetime for bt in self.master_system.battery_technologies.values()])
        return caps

    def _accumulate_myopic_investments(
        self,
        year_inv: dict[str, float],
        y_idx: int,
        built: dict[str, dict[tuple[str, int], np.ndarray]],
    ) -> None:
        """Record a myopic year's technology investments in *built*.

        Keys of *year_inv* index the master's technologies and its network
        buses: one per node in the merged master system, the system's own
        buses on a bus-level master (one node, or development zones; the
        adapter lays a reduced network's results out on them). Entries go to
        ``built[kind][(technology key, y_idx)]`` as per-master-bus arrays, so
        :meth:`_prepare_system_for_myopic_year` can keep each build at its bus.
        """
        sys = self.master_system
        buses = sys.buses or []
        n = len(buses) or sys.num_nodes
        prefixes = (
            ("tech_investment_power_", "tech", list(sys.technologies)),
            ("bat_tech_investment_power_", "bat_tech_power", list(sys.battery_technologies)),
            ("bat_tech_investment_capacity_", "bat_tech_capacity", list(sys.battery_technologies)),
        )
        # Transmission: MW per corridor, both directions counted once
        for pair, mw in corridor_builds(year_inv).items():
            tr = built.setdefault("transfer", {})
            tr[pair] = tr.get(pair, 0.0) + mw
        for inv_key, capacity in year_inv.items():
            conv_kind, conv_idx = _converter_investment_key(inv_key)
            if conv_kind is not None:
                conv = built.setdefault("converter", {})
                conv[(conv_kind, conv_idx)] = conv.get((conv_kind, conv_idx), 0.0) + capacity
                continue
            res_at = _reservoir_investment_key(inv_key)
            if res_at is not None:
                res = built.setdefault("reservoir", {})
                res[res_at] = res.get(res_at, 0.0) + capacity
                continue
            for prefix, kind, keys in prefixes:
                if not inv_key.startswith(prefix):
                    continue
                t_idx, bus_idx = (int(p) for p in inv_key[len(prefix):].split("_")[:2])
                if t_idx < len(keys) and 0 <= bus_idx < n:
                    arr = built[kind].setdefault((keys[t_idx], y_idx), np.zeros(n))
                    arr[bus_idx] += capacity
                break

    def _solve_master_problem_foresight(
        self,
        years_range: list[int],
        demand: np.ndarray,
        hours: int,
        num_nodes: int,
        ev_demand: Optional[np.ndarray] = None,
        total_demand: Optional[np.ndarray] = None,
    ) -> tuple[Optional[dict], Optional[dict]]:
        """
        Solve the master problem for capacity expansion for ALL years at once
        (perfect foresight mode).

        Args:
            years_range: List of years to plan for
            demand: Full demand array (all years)
            hours: Total hours in demand
            num_nodes: Number of nodes

        Returns:
            Tuple of (investments_by_year, retirements_by_year) dictionaries
            or (None, None) if infeasible
        """
        logger.debug(f"Solving master problem for years {years_range[0]}-{years_range[-1]}...")

        try:
            # CRITICAL: Use total_demand (with EV) if available, otherwise base demand
            # Must pass ALL years of demand for proper operational validation
            # The MasterProblem needs demand for each year to select representative days
            # and validate that investments are operationally feasible
            master_demand = total_demand if total_demand is not None else demand

            # Ensure we have enough data for all years
            num_years = len(years_range)
            hours_needed = num_years * HOURS_STD_YEAR
            if master_demand.shape[0] < hours_needed:
                # Tile demand to cover all years if needed
                tiles_needed = (hours_needed + master_demand.shape[0] - 1) // master_demand.shape[0]
                master_demand = np.tile(master_demand, (tiles_needed, 1))[:hours_needed, :]
                logger.warning(f"Demand data shorter than planning horizon, tiled to {master_demand.shape[0]} hours")

            logger.debug(f"  Master problem demand shape: {master_demand.shape} (hours x nodes)")

            # Get config values for master problem
            temporal = self.config.temporal
            master_cfg = getattr(self.config, 'master_problem', None)
            primary = self.primary_system

            # Get temporal resolution from config (default 1 hour if not specified)
            resolution_hours = getattr(temporal, 'resolution_hours', 1)

            # Aggregate demand to configured temporal resolution
            # Uses MAX aggregation to preserve peak demand for capacity planning
            if resolution_hours > 1:
                master_demand_aggregated = aggregate_demand_to_resolution(
                    master_demand,
                    target_hours=resolution_hours
                )
                logger.debug(
                    f"  Aggregated demand from {master_demand.shape[0]} to "
                    f"{master_demand_aggregated.shape[0]} timesteps "
                    f"(resolution: {resolution_hours}h)"
                )
            else:
                master_demand_aggregated = master_demand

            # Calculate initial RE penetration from existing renewable capacity
            # Use first year demand (before aggregation for more accurate calculation)
            first_year_hours = hours_for_year(years_range[0])
            first_year_demand = master_demand[:min(first_year_hours, master_demand.shape[0]), :]
            initial_re = self._calculate_initial_re_penetration(first_year_demand)
            logger.debug(f"Initial RE penetration: {initial_re:.2%}")

            # Per-system RE for foresight mode
            foresight_per_system_re = self._calculate_per_system_initial_re(first_year_demand)
            foresight_sys_ranges: list[tuple] = []
            if self._system_node_offsets and len(self._system_node_offsets) > 1:
                sys_names = list(self._system_node_offsets.keys())
                for i, sname in enumerate(sys_names):
                    off = self._system_node_offsets[sname]
                    if i + 1 < len(sys_names):
                        cnt = list(self._system_node_offsets.values())[i + 1] - off
                    else:
                        cnt = first_year_demand.shape[1] - off
                    sys_init_re = foresight_per_system_re.get(sname, initial_re)
                    foresight_sys_ranges.append((sname, off + 1, cnt, sys_init_re,
                                                 *self._system_re_policy(sname)))
                logger.debug(f"Per-system initial RE (foresight): {foresight_per_system_re}")
            # Each system's RE path, for the summary table
            self._master_re_ranges = foresight_sys_ranges
            # The RE targets, in the years that declare one
            re_paths = self._re_target_paths(years_range, foresight_sys_ranges, initial_re)
            self._warn_re_targets_outside_plan(years_range)

            # --- TSAM clustering (if enabled) ---
            use_tsam = master_cfg.use_tsam if master_cfg else False
            tsam_starts = []
            tsam_weights = []
            tsam_day_period = []

            # The representative days (or TSAM periods) and the critical
            # days: the same for every year (chosen once)
            day_plan = self._master_day_plan(master_demand_aggregated, num_years,
                                             resolution_hours)
            if use_tsam:
                # Each year on its own block of the demand and profiles
                hours_per_year = HOURS_STD_YEAR // resolution_hours
                tsam = day_plan.tsam
                for y_idx in range(num_years):
                    # Absolute position, 1-indexed for Julia
                    tsam_starts.append([s + y_idx * hours_per_year + 1
                                        for s in tsam.period_start_hours])
                    tsam_weights.append(list(tsam.period_weights))
                    # The period of each day of the year (1-indexed)
                    tsam_day_period.append([k + 1 for k in tsam.day_period])

            # --- Stochastic scenarios (if enabled) ---
            use_stochastic = master_cfg.stochastic if master_cfg else False
            stochastic_scenario_dicts: list[dict] = []

            if use_stochastic:
                scenarios = getattr(primary, 'stochastic_scenarios', [])
                if scenarios:
                    total_prob = sum(s.probability for s in scenarios)
                    if abs(total_prob - 1.0) > 1e-6:
                        logger.error(
                            f"Stochastic scenario probabilities sum to "
                            f"{total_prob:.4f}, must sum to 1.0. "
                            f"Falling back to deterministic."
                        )
                        use_stochastic = False
                    else:
                        for sc in scenarios:
                            sc_dict = {
                                "name": sc.name,
                                "probability": sc.probability,
                                "multipliers": sc.multipliers.model_dump()
                                if hasattr(sc.multipliers, 'model_dump')
                                else {},
                            }
                            stochastic_scenario_dicts.append(sc_dict)
                        logger.debug(
                            f"  Stochastic mode: {len(scenarios)} scenarios — "
                            + ", ".join(
                                f"{s.name} (p={s.probability:.2f})"
                                for s in scenarios
                            )
                        )
                else:
                    logger.warning(
                        "Stochastic mode enabled but no scenarios defined. "
                        "Falling back to deterministic."
                    )
                    use_stochastic = False

            # Create MasterProblem adapter
            master = MasterProblemAdapter(
                config=self.config,
                years=years_range,
                base_year=years_range[0],
                demand=master_demand_aggregated,  # Pass aggregated demand for operational validation
                investment_zones=self._investment_zones(master_demand_aggregated),
                # The demand above already holds every year (multi-year file,
                # tiled first year, EV S-curve); growing it again here made the
                # master plan for more demand than the dispatch serves.
                demand_growth=0.0,
                discount_rate=getattr(primary, 'discount_rate', 0.05),
                max_annual_investment=getattr(primary, 'max_annual_investment', 1e9),
                budget_scope=getattr(primary, 'budget_scope', 'investment'),
                target_re_penetration=getattr(primary, 'target_re_penetration', 0.5),
                initial_re_penetration=initial_re,
                min_re_increment=getattr(primary, 'min_annual_increment', 0.0),
                max_re_increment=getattr(primary, 'max_annual_increment', 0.10),
                system_node_ranges=foresight_sys_ranges,
                re_target_override={(s + 1, y + 1): share for s, path in enumerate(re_paths)
                                    for y, share in enumerate(path)},
                fuel_price_base_year=self._fuel_price_base_year(years_range[0]),
                # Use configured temporal resolution (e.g., 6 hours reduces model size 6x)
                temporal_resolution_hours=resolution_hours,
                investment_resolution_hours=getattr(temporal, 'investment_resolution', HOURS_STD_YEAR),
                representative_days_per_year=master_cfg.representative_days if master_cfg else 5,
                min_day_separation=master_cfg.min_day_separation if master_cfg else 5,
                rep_day_offsets=day_plan.rep_day_offsets,
                critical_day_offsets=day_plan.critical_day_offsets,
                rep_day_weights=day_plan.rep_day_weights,
                storage_firm_hours=day_plan.storage_firm_hours,
                solver_method=master_cfg.solver_method if master_cfg else "monolithic",
                benders_max_iterations=master_cfg.benders_max_iterations if master_cfg else 50,
                benders_tolerance=master_cfg.benders_tolerance if master_cfg else 1e-4,
                benders_processes=master_cfg.benders_processes if master_cfg else 0,
                # TSAM parameters
                use_tsam=use_tsam,
                tsam_period_start_hours=tsam_starts,
                tsam_period_weights=tsam_weights,
                tsam_day_period=tsam_day_period,
                tsam_inter_period_linking=(
                    master_cfg.tsam_inter_period_linking if master_cfg else True
                ),
                tsam_critical_periods=day_plan.tsam.critical_periods if use_tsam else None,
                # Stochastic parameters
                use_stochastic=use_stochastic,
                stochastic_scenarios=stochastic_scenario_dicts,
                # Config path for resolving relative availability/inflow paths
                config_path=str(self.config_path) if self.config_path else None,
                # Pre-loaded availability cache (includes zone-extended profiles)
                availability_cache=self._availability_cache,
                inflow_cache=getattr(self, "_inflow_cache", None),
                date_start=self._data_start().strftime("%d/%m/%Y %H:%M"),
                system_config=self.master_system,
                # Fuel balance, fuel infrastructure and electrolyzers (#89)
                primary_energy=self._master_fuel_kwargs(self.master_system, years_range[-1]),
                debug_lp_dir=self._benders_debug_lp_dir(),
            )

            # --- MGA mode ---
            mga_cfg = getattr(master_cfg, 'mga', None)
            use_mga = mga_cfg is not None and getattr(mga_cfg, 'enabled', False)

            if use_mga:
                from esfex.bridge.adapters import MGAAdapter

                # Before the NPV retirement too: one method for the whole run
                master.solve_monolithic_instead(
                    ["alternative plans (mga.enabled: MGA and SPORES)"])
                if master.npv_retirement:
                    # The NPV retirement first; the alternatives keep the
                    # units it retires
                    master.build_model(use_representative_days=True)
                    if master.solve() != 1:
                        logger.error("Master problem not optimal (NPV retirement before MGA)")
                        return None, None

                logger.info("=" * 60)
                logger.info(
                    f"MGA MODE ENABLED  "
                    f"(K={mga_cfg.num_alternatives}, slack={mga_cfg.slack_fraction*100:.1f}%)"
                )
                logger.info("=" * 60)

                mga = MGAAdapter(master, mga_cfg)
                mga_result = mga.run(use_representative_days=True)

                # Export all alternatives to main results HDF5
                self._export_mga_to_hdf5(mga_result, years_range, self._hdf5_path)

                # Asked for alternatives and got none: the run has not done
                # what it was asked. The cost-optimal plan is in the results.
                requested = mga_result['requested_alternatives']
                if requested > 0 and mga_result['num_alternatives'] <= 1:
                    raise RunAbortedError(
                        f"{mga_result['method'].upper()}: none of the {requested} alternatives "
                        f"asked for was solved ("
                        + "; ".join(mga_result['failures'] or ["no solve reported"])
                        + f"). The cost-optimal plan is in {self._hdf5_path} (mga group)."
                    )

                # Use cost-optimal (alternative 0) for operational dispatch
                result = mga_result['alternatives'][0]
            else:
                master.build_model(use_representative_days=True)

                # LP file for debugging and the LP-level sensitivity analysis,
                # only on request: a large master's LP takes GB and minutes
                lp_file = self._master_debug_lp_path()
                if lp_file is not None and master.solver_method != "benders":
                    master.write_lp(str(lp_file))
                    logger.info(f"Master problem LP exported to: {lp_file}")

                status = master.solve()

                if status != 1:  # Not optimal
                    logger.error(f"Master problem not optimal (status={status})")
                    return None, None

                self._record_master_diagnostics(master, "Master")
                self._record_master_operation(master)
                # Extract investment decisions for each year
                result = master.get_solution_values()
                # One solve plans every year (MGA's alternatives record none)
                if isinstance(getattr(master, "loss_totals", None), dict):
                    fit = sum_line_losses([master.loss_totals])
                    self._master_line_losses = dict.fromkeys(years_range, fit)
                    log_line_losses("Master problem", fit)
                    # The quadratic losses start from a lossless LP: the file
                    # keeps the last one solved, with the losses of the plan
                    if lp_file is not None and fit["solves"] > 1:
                        master.write_lp(str(lp_file))

            # Use the legacy-compatible solution structure keyed by actual year
            solution = result.get('solution', {})
            # The capital of each year's budget and the renewable shares of
            # demand, for the dispatch's operating budget and growth cap
            self._record_plan_limits(
                result, list(years_range),
                anchors=({rng[0]: rng[3] for rng in foresight_sys_ranges}
                         or {"global": initial_re}))
            # Fuel storage, routes and electrolyzers, for the dispatch (#89)
            self._store_master_fuel(master, result, list(years_range))
            # Units the NPV-based retirement retired: out of service from
            # the first year
            self._record_npv_retirements(master, years_range[0])

            investments_by_year = {}
            retirements_by_year = {}

            # Also get structured data for retirement analysis
            gen_life_ext = result.get('gen_life_extension', {})

            for year in years_range:
                year_data = solution.get(year, {})

                # Technology, battery (power and energy), transmission,
                # converter and reservoir investments, per node / pair
                year_inv = master_year_builds(year_data)

                investments_by_year[year] = year_inv

                # Collect retirements (from life extension decisions)
                year_ret = {}
                y_idx = years_range.index(year)
                year_key = y_idx + 1  # Julia uses 1-based indexing for structured data

                if year_key in gen_life_ext:
                    for gen_idx, node_values in gen_life_ext[year_key].items():
                        # node_values: 1.0/0.0 per master location (bus on
                        # a bus-level master); share of the unit's capacity
                        py_idx = int(gen_idx) - 1  # Convert to 0-indexed
                        retired = self._retired_share(py_idx, node_values, year)
                        if retired > 0.01:  # threshold to avoid floating point noise
                            year_ret[f'gen_{py_idx}'] = retired

                retirements_by_year[year] = year_ret

            # Log summary
            total_inv = sum(len(v) for v in investments_by_year.values())
            total_ret = sum(len(v) for v in retirements_by_year.values())
            logger.info(f"Master problem solved: {total_inv} investments, {total_ret} retirements across {len(years_range)} years")

            # Log detailed investment/retirement information (verbose only)
            if self.config.solver.verbose:
                self._log_master_problem_details(result, years_range)

            # Build cumulative capacities per year from MasterProblem result
            # This correctly handles: existing (with age-based retirement + degradation)
            # + investments (each with its own age tracking)
            cumulative_capacities_by_year = {}
            cumul_gen = result.get('cumulative_gen_capacity', {})
            cumul_bat = result.get('cumulative_bat_capacity', {})
            cumul_bat_pow = result.get('cumulative_bat_power', {})
            cumul_tech = result.get('cumulative_tech_capacity', {})
            cumul_bat_tech_pow = result.get('cumulative_bat_tech_power', {})
            cumul_bat_tech_cap = result.get('cumulative_bat_tech_capacity', {})
            bt_lifetimes = [bt.lifetime for bt in self.master_system.battery_technologies.values()]
            for year in years_range:
                y_idx = years_range.index(year)
                year_key = y_idx + 1  # Julia 1-based
                cumulative_capacities_by_year[year] = {
                    'gen': cumul_gen.get(year_key, {}),
                    'bat': cumul_bat.get(year_key, {}),
                    'bat_power': cumul_bat_pow.get(year_key, {}),
                    'tech': cumul_tech.get(year_key, {}),
                    'bat_tech_power': cumul_bat_tech_pow.get(year_key, {}),
                    'bat_tech_capacity': cumul_bat_tech_cap.get(year_key, {}),
                    # Rated, for the fixed O&M (the two above are degraded)
                    'bat_tech_power_rated': rated_bat_tech_power(
                        result.get('bat_tech_power_investment', {}), year_key, bt_lifetimes),
                }

            # Each year's RE target, as the master had it (RE-1). The share
            # the plan reached (re_penetration_by_year) was handed on
            # instead: a target for the dispatch even without one
            re_targets_by_year = dispatch_re_targets(years_range, re_paths)

            return investments_by_year, retirements_by_year, cumulative_capacities_by_year, re_targets_by_year

        except RunAbortedError:
            # It says why the run stops (e.g. no MGA alternative was solved)
            raise
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            logger.error(f"Master problem failed: {e}\n{tb}")
            console.print(f"[bold red]Master problem error:[/bold red] {e}")
            console.print(f"[dim]{tb}[/dim]")
            return None, None, None, None

    def _node_demand_mwh(self, num_nodes: int) -> Optional[np.ndarray]:
        """Demand of each node over the horizon (base and EV), MWh; None
        when the runner holds none of the right shape."""
        base = getattr(self, "_base_demand", None)
        if base is None:
            return None
        base = np.asarray(base, dtype=float)
        if base.ndim != 2 or base.shape[1] != num_nodes:
            return None
        total = base.sum(axis=0)
        ev = getattr(self, "_ev_demand", None)
        if ev is not None:
            ev = np.asarray(ev, dtype=float)
            if ev.ndim == 2 and ev.shape[1] == num_nodes:
                total = total + ev.sum(axis=0)
        return total

    def _export_mga_to_hdf5(
        self,
        mga_result: dict,
        years_range: list[int],
        hdf5_path: Optional[Path] = None,
    ) -> None:
        """
        Export MGA alternatives into the main results HDF5 file.

        Writes data under ``/mga/`` group:
            /mga/
                @attrs: num_alternatives, slack_fraction, optimal_cost, years
                alternative_0/  (cost-optimal)
                alternative_1/  (diversity alternative)
                ...
                generator_names, battery_names
                systems/  (per-system split, if multi-system)
        """
        import h5py

        if hdf5_path is None or not hdf5_path.exists():
            logger.warning("MGA export skipped: no HDF5 path provided")
            return

        num_alts = mga_result['num_alternatives']
        num_years = len(years_range)
        gen_names = self._gen_names
        bat_names = self._bat_names
        num_nodes = self._num_nodes

        node_demand = self._node_demand_mwh(num_nodes)

        with h5py.File(hdf5_path, "a") as f:
            # Remove previous MGA data if re-running
            if "mga" in f:
                del f["mga"]

            mga = f.create_group("mga")

            # Metadata
            mga.attrs["num_alternatives"] = num_alts
            # Asked for (without the cost-optimal plan) and not solved
            mga.attrs["requested_alternatives"] = int(
                mga_result.get('requested_alternatives', max(num_alts - 1, 0)))
            mga.attrs["failures"] = [str(x) for x in mga_result.get('failures', [])]
            mga.attrs["slack_fraction"] = mga_result['slack_fraction']
            mga.attrs["optimal_cost"] = mga_result['optimal_cost']
            mga.attrs["export_timestamp"] = datetime.now().isoformat()
            mga.attrs["years"] = years_range
            # SPORES roadmap (Phase 4): identify the generation method
            # at the group root so the viewer can pick the right colour
            # / labelling strategy. Defaults to "mga" for back-compat
            # when the adapter doesn't emit it (pre-Phase-3 caches).
            mga.attrs["method"] = mga_result.get('method', 'mga')
            # Distinct objectives in display order; useful as a legend
            # cache (the per-alt attrs below carry the authoritative tag).
            method_objectives = [
                alt.get('objective', 'hsj_diversity')
                for alt in mga_result['alternatives']
                if not alt.get('is_optimal', False)
            ]
            seen = set()
            unique_objectives = [
                o for o in method_objectives
                if not (o in seen or seen.add(o))
            ]
            mga.attrs["objectives"] = unique_objectives

            for alt in mga_result['alternatives']:
                alt_id = alt['alternative_id']
                grp = mga.create_group(f"alternative_{alt_id}")

                grp.attrs["alternative_id"] = alt_id
                grp.attrs["is_optimal"] = alt['is_optimal']
                grp.attrs["cost"] = alt['cost']
                if alt['diversity_objective'] is not None:
                    grp.attrs["diversity_objective"] = alt['diversity_objective']
                # SPORES roadmap (Phase 4): per-alt objective tag. For
                # the cost-optimal seed this is "cost_optimal"; for
                # method='mga' alts it's always "hsj_diversity"; for
                # method='spores' it's the SporesObjective enum value
                # that produced the alt (e.g. "capacity_scores").
                grp.attrs["objective"] = alt.get(
                    'objective',
                    'cost_optimal' if alt['is_optimal'] else 'hsj_diversity'
                )

                # RE penetration
                re_pen = alt.get('re_penetration_by_year', np.zeros(num_years))
                if hasattr(re_pen, '__len__'):
                    grp.create_dataset("re_penetration", data=np.array(re_pen))

                solution = alt.get('solution', {})

                # Technology investments: (years, technologies, nodes)
                tech_names = list(self.primary_system.technologies.keys())
                tech_inv_arr = np.zeros((num_years, max(len(tech_names), 1), num_nodes))
                for y_idx, year in enumerate(years_range):
                    year_data = solution.get(year, {})
                    for key, val in year_data.get('tech_investment', {}).items():
                        parts = key.split('_')
                        t_idx = int(parts[-2])
                        n_idx = self._master_index_node(int(parts[-1]))
                        if t_idx < len(tech_names) and n_idx < num_nodes:
                            tech_inv_arr[y_idx, t_idx, n_idx] += val
                grp.create_dataset("tech_investment", data=tech_inv_arr)

                # Battery technology power investments: (years, bat_techs, nodes)
                bat_tech_names = list(self.primary_system.battery_technologies.keys())
                bat_tech_pow_arr = np.zeros((num_years, max(len(bat_tech_names), 1), num_nodes))
                for y_idx, year in enumerate(years_range):
                    year_data = solution.get(year, {})
                    for key, val in year_data.get('bat_tech_power_investment', {}).items():
                        parts = key.split('_')
                        bt_idx = int(parts[-2])
                        n_idx = self._master_index_node(int(parts[-1]))
                        if bt_idx < len(bat_tech_names) and n_idx < num_nodes:
                            bat_tech_pow_arr[y_idx, bt_idx, n_idx] += val
                grp.create_dataset("bat_tech_power_investment", data=bat_tech_pow_arr)
                # Equity of the plan's builds (MW of the candidate
                # technologies and battery power, over the horizon): among
                # the nodes by their demand, and among the technologies
                built = tech_inv_arr.sum(axis=0)
                built_bat = bat_tech_pow_arr.sum(axis=0)
                grp.attrs["gini_nodes"] = gini_coefficient(
                    built.sum(axis=0) + built_bat.sum(axis=0), node_demand)
                grp.attrs["gini_technologies"] = gini_coefficient(
                    np.concatenate([built.sum(axis=1)[:len(tech_names)],
                                    built_bat.sum(axis=1)[:len(bat_tech_names)]]))

                # Battery technology capacity investments: (years, bat_techs, nodes)
                bat_tech_cap_arr = np.zeros((num_years, max(len(bat_tech_names), 1), num_nodes))
                for y_idx, year in enumerate(years_range):
                    year_data = solution.get(year, {})
                    for key, val in year_data.get('bat_tech_capacity_investment', {}).items():
                        parts = key.split('_')
                        bt_idx = int(parts[-2])
                        n_idx = self._master_index_node(int(parts[-1]))
                        if bt_idx < len(bat_tech_names) and n_idx < num_nodes:
                            bat_tech_cap_arr[y_idx, bt_idx, n_idx] += val
                grp.create_dataset("bat_tech_capacity_investment", data=bat_tech_cap_arr)

                # Transmission investments: stored as variable-length records
                trans_records = []
                for y_idx, year in enumerate(years_range):
                    year_data = solution.get(year, {})
                    node_transfers = self._master_investments_by_node(
                        year_data.get('transfer_investment', {}))
                    for key, val in node_transfers.items():
                        parts = key.split('_')
                        i_idx = int(parts[-2])
                        j_idx = int(parts[-1])
                        trans_records.append([year, i_idx, j_idx, val])
                if trans_records:
                    grp.create_dataset(
                        "transfer_investment",
                        data=np.array(trans_records),
                    )

                # Cumulative capacities
                cumul_gen = alt.get('cumulative_gen_capacity', {})
                cumul_gen_arr = np.zeros((num_years, len(gen_names), num_nodes))
                for y_idx_jl, gen_data in cumul_gen.items():
                    y_idx = int(y_idx_jl) - 1
                    if 0 <= y_idx < num_years:
                        for g_jl, node_vals in gen_data.items():
                            g_idx = int(g_jl) - 1
                            if 0 <= g_idx < len(gen_names):
                                vals = np.asarray(node_vals).ravel()
                                # Master returns per-bus vectors; collapse
                                # to per-node so the destination shape
                                # ``[year, gen, node]`` is respected even
                                # when master's bus count differs from the
                                # primary system's node count (e.g. when
                                # the master ran on a 19-bus topology
                                # while ``num_nodes`` reflects the merged
                                # 1-node system view).
                                if len(vals) > num_nodes:
                                    # Sum over buses into the single node
                                    # (or take max if you prefer peak); for
                                    # MGA reporting the sum is most natural.
                                    vals = np.array([vals.sum()])
                                n_to_copy = min(len(vals), num_nodes)
                                cumul_gen_arr[y_idx, g_idx, :n_to_copy] = vals[:n_to_copy]
                grp.create_dataset("cumulative_gen_capacity", data=cumul_gen_arr)

            # Store generator and battery names for reference
            if gen_names:
                mga.create_dataset(
                    "generator_names",
                    data=[n.encode('utf-8') for n in gen_names],
                )
            if bat_names:
                mga.create_dataset(
                    "battery_names",
                    data=[n.encode('utf-8') for n in bat_names],
                )

            # ── Per-system split of MGA alternatives ──
            if self._system_node_offsets and len(self._system_node_offsets) > 1:
                mapping = self._build_system_unit_mapping()
                mga.attrs["num_systems"] = len(mapping)

                systems_grp = mga.create_group("systems")
                for sname, smap in mapping.items():
                    sg = systems_grp.create_group(sname)
                    sg.attrs["node_offset"] = smap["node_offset"]
                    sg.attrs["node_count"] = smap["node_count"]

                    off = smap["node_offset"]
                    cnt = smap["node_count"]

                    # Filter technologies belonging to this system
                    sys_tech_indices: list[int] = []
                    tech_names_all = list(self.primary_system.technologies.keys())
                    for t_idx, tk in enumerate(tech_names_all):
                        if tk.startswith(f"{sname}__"):
                            sys_tech_indices.append(t_idx)

                    sys_bat_tech_indices: list[int] = []
                    bat_tech_names_all = list(self.primary_system.battery_technologies.keys())
                    for bt_idx, btk in enumerate(bat_tech_names_all):
                        if btk.startswith(f"{sname}__"):
                            sys_bat_tech_indices.append(bt_idx)

                    # Slice each alternative
                    for alt in mga_result['alternatives']:
                        alt_id = alt['alternative_id']
                        src_grp = mga[f"alternative_{alt_id}"]
                        alt_grp = sg.create_group(f"alternative_{alt_id}")
                        alt_grp.attrs["cost"] = alt['cost']

                        # Tech investments sliced: [years, sys_techs, sys_nodes]
                        if "tech_investment" in src_grp:
                            full = src_grp["tech_investment"][:]
                            if sys_tech_indices:
                                sliced = full[:, sys_tech_indices, :][:, :, off:off + cnt]
                                alt_grp.create_dataset("tech_investment", data=sliced)

                        # Battery tech power investments
                        if "bat_tech_power_investment" in src_grp:
                            full = src_grp["bat_tech_power_investment"][:]
                            if sys_bat_tech_indices:
                                sliced = full[:, sys_bat_tech_indices, :][:, :, off:off + cnt]
                                alt_grp.create_dataset("bat_tech_power_investment", data=sliced)

                        # Battery tech capacity investments
                        if "bat_tech_capacity_investment" in src_grp:
                            full = src_grp["bat_tech_capacity_investment"][:]
                            if sys_bat_tech_indices:
                                sliced = full[:, sys_bat_tech_indices, :][:, :, off:off + cnt]
                                alt_grp.create_dataset("bat_tech_capacity_investment", data=sliced)

                        # The system's own equity of builds
                        tech_mw = (src_grp["tech_investment"][:][:, sys_tech_indices, off:off + cnt]
                                   .sum(axis=0) if sys_tech_indices else np.zeros((0, cnt)))
                        bat_mw = (src_grp["bat_tech_power_investment"][:][
                                      :, sys_bat_tech_indices, off:off + cnt].sum(axis=0)
                                  if sys_bat_tech_indices else np.zeros((0, cnt)))
                        alt_grp.attrs["gini_nodes"] = gini_coefficient(
                            tech_mw.sum(axis=0) + bat_mw.sum(axis=0),
                            None if node_demand is None else node_demand[off:off + cnt])
                        alt_grp.attrs["gini_technologies"] = gini_coefficient(
                            np.concatenate([tech_mw.sum(axis=1), bat_mw.sum(axis=1)]))

                        # Cumulative gen capacity — filter by system gen indices
                        if "cumulative_gen_capacity" in src_grp:
                            full = src_grp["cumulative_gen_capacity"][:]
                            sys_g_idxs = smap["gen_indices"]
                            if sys_g_idxs:
                                sliced = full[:, sys_g_idxs, :][:, :, off:off + cnt]
                                alt_grp.create_dataset("cumulative_gen_capacity", data=sliced)

                    # Store per-system gen/bat names
                    if smap["gen_names"]:
                        sg.create_dataset(
                            "generator_names",
                            data=[n.encode('utf-8') for n in smap["gen_names"]],
                        )
                    if smap["bat_names"]:
                        sg.create_dataset(
                            "battery_names",
                            data=[n.encode('utf-8') for n in smap["bat_names"]],
                        )

        logger.info(f"MGA: Exported {num_alts} alternatives to {hdf5_path}:/mga")
        console.print(
            f"[bold green]MGA results exported to:[/bold green] {hdf5_path} (mga group)"
        )

    def _master_index_node(self, idx: int) -> int:
        """Node of index *idx* of the master's per-location results.

        The master solves on the system's buses when they are not one per
        node (``node_bus_mapping_required``: a node with several buses,
        development zones), so ``tech_investment_power_{t}_{n}``,
        ``transfer_investment_{i}_{j}`` and the life-extension arrays are
        indexed by bus there and by node otherwise.
        """
        buses = self.master_system.buses or []
        if self._master_on_buses() and 0 <= idx < len(buses):
            return buses[idx].parent_node
        return idx

    def _investment_zones(self, demand) -> list[list[int]]:
        """The master's investment zones as lists of its nodes (0-based): the
        nodes whose candidates are decided together (see
        :mod:`esfex.investment_zones`). ``master_problem.investment_zones``
        zones are formed in the systems without lists of their own, weighted
        by ``demand`` (steps × nodes); a system's ``investment_zones`` lists
        are taken as written. The virtual node of a development zone, a site
        the case defines by itself, joins no zone. Formed once per run: every
        year of a myopic run plans with the zones of the first.
        """
        cached = getattr(self, "_investment_zones_cache", None)
        if cached is not None:
            return cached
        from esfex.investment_zones import master_investment_zones, network_islands

        master_cfg = self.config.master_problem
        n_zones = int(getattr(master_cfg, "investment_zones", 0) or 0) if master_cfg else 0
        system = self.master_system
        num_nodes = system.num_nodes
        offsets = self._system_node_offsets or {}
        names = sorted(offsets, key=offsets.get) or list(self._system_names[:1])
        # The development zones' virtual nodes come after every system's own
        own_nodes = num_nodes - len(getattr(self, "_zone_mappings", None) or [])
        systems = []
        for i, name in enumerate(names):
            first = int(offsets.get(name, 0))
            last = int(offsets[names[i + 1]]) if i + 1 < len(names) else own_nodes
            systems.append((name, first, last - first,
                            getattr(self.config.systems[name], "investment_zones", None)))
        if n_zones == 0 and all(lists is None for *_, lists in systems):
            self._investment_zones_cache = []
            return []
        nodes = system.nodes
        node_names = list(getattr(nodes, "node_names", None) or [])
        node_names += [f"node_{i}" for i in range(len(node_names), num_nodes)]
        coords = getattr(nodes, "node_coordinates", None)
        coordinates = None
        if coords:
            coordinates = [(c.longitude, c.latitude) if c is not None else None
                           for c in coords]
            coordinates += [None] * (num_nodes - len(coordinates))
        weights = np.zeros(num_nodes)
        arr = np.asarray(demand, dtype=float)
        if arr.ndim == 2:
            k = min(arr.shape[1], num_nodes)
            weights[:k] = arr[:, :k].sum(axis=0)
        zones = master_investment_zones(network_islands(system), systems, node_names,
                                        coordinates, weights, n_zones)
        if zones:
            sizes = sorted(len(z) for z in zones)
            logger.info(
                f"Investment zones: {len(zones)} over {sum(sizes)} of the master's "
                f"{num_nodes} nodes ({sizes[0]} to {sizes[-1]} nodes each); the other "
                f"nodes decide their candidates alone")
        self._investment_zones_cache = zones
        return zones

    def _master_on_buses(self) -> bool:
        """Whether the master's per-location results (investments, life
        extension, cumulative capacities) are indexed by the buses of its
        network rather than by node: it solves on its own buses when they
        are not one per node, in node order (``node_bus_mapping_required``).
        The array length cannot tell: a network can have as many buses as
        nodes without being one bus per node."""
        from esfex.bridge.converters import node_bus_mapping_required

        base = self.master_system
        buses = base.buses or []
        return bool(buses) and node_bus_mapping_required(buses, base.num_nodes)

    def _master_values_by_node(self, values, num_nodes: int) -> np.ndarray:
        """One unit's or technology's per-location master values (MW, MWh)
        as a per-node array: the values of a node's buses are summed on a
        bus-level master (see :meth:`_master_on_buses`)."""
        arr = np.asarray(values, dtype=float)
        out = np.zeros(num_nodes)
        if not self._master_on_buses():
            out[:min(len(arr), num_nodes)] = arr[:num_nodes]
            return out
        for idx, v in enumerate(arr):
            node = self._master_index_node(idx)
            if 0 <= node < num_nodes:
                out[node] += v
        return out

    def _node_investments(self, investments: dict) -> dict:
        """A year's builds of the master, one number per key and node (as
        the results file records them)."""
        return self._master_investments_by_node({
            key: float(np.sum(value)) for key, value in investments.items()})

    def _master_investments_by_node(self, investments: dict) -> dict:
        """*investments* (``{key: value}`` of the master) with each key's
        location index turned into its node, values of a node's buses summed
        (``transfer_investment``: one key per pair of nodes, the lower node
        first; within one node dropped). Identity on a node-level master."""
        out: dict = {}
        for key, value in investments.items():
            parts = str(key).split("_")
            try:
                if key.startswith("transfer_investment_") and len(parts) >= 4:
                    i, j = self._master_index_node(int(parts[2])), self._master_index_node(int(parts[3]))
                    if i == j:
                        continue
                    key = f"transfer_investment_{min(i, j)}_{max(i, j)}"
                elif key.startswith(("tech_investment_", "bat_tech_investment_",
                                     "reservoir_investment_")):
                    parts[-1] = str(self._master_index_node(int(parts[-1])))
                    key = "_".join(parts)
            except ValueError:
                pass
            out[key] = out[key] + float(value) if key in out else value
        return out

    def _record_npv_retirements(self, master, year: int) -> list[dict]:
        """Add the units *master*'s NPV-based retirement retired to
        ``self._npv_retirements``, out of service from *year* on, with the
        configured MW at their node (``capacity_mw``) and its share of the
        unit's configured MW (``share``). Returns the added records."""
        added = []
        for r in getattr(master, "npv_retirements", None) or []:
            units = (self.master_system.generators if r["kind"] == "generator"
                     else self.master_system.batteries)
            unit = units.get(r["key"])
            if unit is None:
                continue
            field = "rated_power" if r["kind"] == "generator" else "MaxDischargePower"
            per_node = [float(v) for v in (getattr(unit, field, None) or [])]
            node = int(r["node"])
            mw = per_node[node] if 0 <= node < len(per_node) else 0.0
            total = sum(per_node)
            rec = dict(r, year=int(year), index=list(units).index(r["key"]),
                       capacity_mw=mw,
                       share=min(1.0, mw / total) if total > 0 else 0.0)
            self._npv_retirements.append(rec)
            added.append(rec)
        return added

    def _apply_npv_retirements(self, units_config: dict[str, Any], year: int) -> None:
        """Batteries the NPV-based retirement retired by *year*: no power or
        energy at their node in the dispatch. (A retired generator already
        has no capacity there: the master's cumulative capacity is 0.)"""
        num_nodes = self.primary_system.nodes.num_nodes or 1
        for r in self._npv_retirements:
            if r["kind"] != "battery" or r["year"] > year:
                continue
            unit = units_config.get(r["key"])
            node = int(r["node"])
            if unit is None or not 0 <= node < num_nodes:
                continue
            for f in ("MaxChargePower", "MaxDischargePower", "capacity", "rated_power"):
                if f in unit:
                    vals = [float(x) for x in _per_node_list(unit.get(f, [0.0]), num_nodes)]
                    vals[node] = 0.0
                    unit[f] = vals

    def _record_master_diagnostics(self, master, prefix: str) -> None:
        """Keep the solved *master*'s binding constraints, duals and paid
        slacks (:meth:`MasterProblemAdapter.diagnostics`) in
        ``master_diagnostics`` and log their digest (a few INFO lines).
        Nothing under Benders or when the extraction fails."""
        from esfex.io.master_diagnostics import digest_lines

        diagnostics = getattr(master, "diagnostics", None)
        groups = diagnostics() if callable(diagnostics) else None
        if not groups:
            return
        self.master_diagnostics.update(groups)
        for line in digest_lines(groups, prefix=prefix):
            logger.info(line)

    def _record_master_operation(self, master, years: Optional[list[int]] = None) -> None:
        """Keep the solved master's operation on the days it models
        (``master.master_operation()``) in ``self._master_operation``, only
        its *years* when given (a myopic master plans one), with each day's
        date. Never fails the run."""
        get = getattr(master, "master_operation", None)
        if get is None:
            return
        from esfex.io.master_operation import add_dates, add_operation
        try:
            add_operation(self._master_operation, get(), keep_years=years)
            self._master_operation_step = max(1, int(getattr(master, "temporal_resolution_hours", 1)))
            add_dates(self._master_operation, self._data_start(), self._master_first_year,
                      self._master_operation_step)
        except Exception as e:  # output only: never fail the run
            logger.warning(f"The master's operation was not extracted: {e}")

    def _write_master_operation(self, path: Optional[Path]) -> None:
        """Write the years of the master's operation not written yet to
        ``/master`` of the results file (``esfex.io.master_operation``): a
        myopic run writes each year with its checkpoint, so the file holds
        the years a resume restores. Nothing without any."""
        if path is None or not self._master_operation:
            return
        from esfex.io.master_operation import add_operation, write_master_operation
        years = sorted({int(y) for y in self._master_operation.get("days", {}).get("year", [])}
                       - self._master_operation_written)
        if not years:
            return
        part: dict = {}
        add_operation(part, self._master_operation, keep_years=years)
        try:
            write_master_operation(path, part, self._master_operation_step)
            self._master_operation_written.update(years)
        except Exception as e:  # output only: never fail the run
            logger.warning(f"Writing the master's operation failed: {e}")

    def _write_master_diagnostics(self, path: Optional[Path]) -> None:
        """Write ``master_diagnostics`` under ``/diagnostics/master`` of the
        results file (``esfex.io.master_diagnostics``); nothing without
        any."""
        if path is None or not self.master_diagnostics:
            return
        from esfex.io.master_diagnostics import write_master_diagnostics

        master_cfg = getattr(self.config, "master_problem", None)
        try:
            write_master_diagnostics(
                path, self.master_diagnostics,
                planning_mode=str(getattr(master_cfg, "planning_mode", "perfect_foresight")))
        except Exception as e:  # diagnosis only: never fail the run
            logger.warning(f"Writing the master diagnostics failed: {e}")

    # ------------------------------------------------------------------
    # Checkpoints of a myopic run (esfex.io.checkpoint)
    # ------------------------------------------------------------------
    def _start_checkpoints(self, hdf5_path: Path, master_only: bool,
                           years_range: list[int], ops_only: Optional[set]) -> None:
        """Checkpoint this run (``self._ckpt``) when it is a myopic
        development run: the case's fingerprint and the run's years now,
        then after every master year and every dispatched year
        (:meth:`_write_checkpoint`). A resumed run continues the checkpoint
        of the run it resumes."""
        from esfex.io.checkpoint import checkpoint_path

        self._ckpt = None
        master_cfg = getattr(self.config, "master_problem", None)
        case = getattr(self, "_case_fingerprint", None)
        if (master_only or case is None or self.config.simulation_mode != "development"
                or getattr(master_cfg, "planning_mode", None) != "myopic"):
            return
        now = datetime.now().isoformat(timespec="seconds")
        plan = getattr(self, "resume_plan", None)
        if plan is not None:
            ckpt = {k: deepcopy(v) for k, v in plan.doc.items() if k != "state"}
            ckpt["case"] = case
            ckpt["resumes"] = list(ckpt.get("resumes") or []) + [
                {"time": now, "from_year": plan.resume_year, "phase": plan.phase,
                 "forced": list(plan.forced)}]
        else:
            ckpt = {
                "status": "running", "phase": PHASE_MASTER, "created": now,
                "results_file": hdf5_path.name,
                "config_file": str(Path(self.config_path).resolve()) if self.config_path else "",
                "case": case,
                "run": {"years": len(years_range), "start_year": years_range[0],
                        "dispatch_years": sorted(ops_only) if ops_only is not None else None},
                "master": {"completed_years": []},
                "dispatch": {"completed": []},
            }
        self._ckpt = ckpt
        self._ckpt_path = checkpoint_path(hdf5_path)
        self._ckpt_dispatch_start = min(ops_only) if ops_only else years_range[0]
        try:
            import h5py

            with h5py.File(hdf5_path, "a") as f:
                f.attrs["checkpoint"] = self._ckpt_path.name
        except Exception as e:
            logger.debug(f"Could not name the checkpoint in {hdf5_path}: {e}")
        if plan is None:
            self._write_checkpoint(PHASE_MASTER, years_range[0])

    def _write_checkpoint(self, phase: str, resume_year: Optional[int], *,
                          completed: Optional["YearResults"] = None,
                          master_year: Optional[int] = None,
                          master_state: Optional[dict] = None) -> None:
        """Rewrite the run's checkpoint (nothing when it keeps none): *phase*
        reached, the year a resume starts at (*resume_year*; None after the
        last master year: the first dispatch year; after the last dispatched
        year: none left), the master year or
        dispatched year (*completed*) just finished, and the state the next
        year needs: the myopic master loop's (*master_state*) in phase
        ``master``, the master plan and the dispatch carry-over in phase
        ``dispatch``, none once complete. A failed write is logged and the
        run goes on: a resume then repeats the years after the last
        checkpoint written."""
        ckpt = getattr(self, "_ckpt", None)
        if ckpt is None:
            return
        from esfex.api.diagnostics import active_collector
        from esfex.io.checkpoint import write_checkpoint

        if master_year is not None:
            ckpt["master"]["completed_years"].append(int(master_year))
        if completed is not None:
            ckpt["dispatch"]["completed"].append({
                "year": int(completed.year), "feasible": bool(completed.feasible),
                "objective": float(completed.objective)})
        done = ckpt["dispatch"]["completed"]
        ckpt["phase"] = phase
        ckpt["status"] = "complete" if phase == PHASE_COMPLETE else "running"
        ckpt["last_completed_year"] = done[-1]["year"] if done else None
        if resume_year is not None:
            ckpt["resume_at"] = {"phase": phase, "year": int(resume_year)}
        elif phase == PHASE_MASTER:
            ckpt["resume_at"] = {"phase": PHASE_DISPATCH, "year": self._ckpt_dispatch_start}
        else:
            ckpt["resume_at"] = None
        collector = active_collector()
        ckpt["warnings"] = collector.summary().to_dict() if collector is not None else None
        if phase == PHASE_DISPATCH:
            state = self._dispatch_checkpoint_state()
        elif phase == PHASE_COMPLETE:
            state = None
        else:
            state = {"master": master_state} if master_state is not None else None
        try:
            write_checkpoint(self._ckpt_path, dict(ckpt, state=state))
        except Exception as e:  # never fail a run over its checkpoint
            logger.warning(f"Checkpoint not written ({type(e).__name__}: {e}); a resumed "
                           f"run would repeat the years after the previous one")

    def _dispatch_checkpoint_state(self) -> dict:
        """What the dispatch of the remaining years needs: the master plan
        of every year and what the master recorded besides (fuel capacity,
        NPV retirements, yearly costs, diagnostics), and the carry-over of
        the last dispatched year (``state.boundary_conditions``: fuel tank
        levels and fuel in transit; the unit-indexed entries are reset at
        each year's start), with the capital of each year's budget and the
        renewable shares of demand, the plan's and the dispatched years',
        that the operating budget and the growth cap of the dispatch read."""
        investments, retirements, caps, re_targets = self._master_plan
        return {
            "master_plan": {"investments": investments, "retirements": retirements,
                            "cumulative_caps": caps, "re_targets": re_targets},
            "master_fuel_by_year": getattr(self, "_master_fuel_by_year", None) or {},
            "npv_retirements": self._npv_retirements,
            "myopic_year_costs": self.myopic_year_costs,
            "master_diagnostics": self.master_diagnostics,
            "plan_budget_investment": self._plan_budget_investment,
            "plan_re_share": self._plan_re_share,
            "dispatch_re_share": self._dispatch_re_share,
            "boundary_conditions": self.state.boundary_conditions if self.state else {},
            "primary_energy_capacities": (self.state.primary_energy_capacities
                                          if self.state else {}),
        }

    def _restore_master_plan(self, state: dict) -> tuple:
        """The master plan a dispatch-phase checkpoint holds, with what the
        master recorded besides restored on ``self``: ``(investments,
        retirements, cumulative capacities, RE targets)`` by year."""
        mp = state["master_plan"]
        self._master_fuel_by_year = state.get("master_fuel_by_year") or {}
        self._npv_retirements = list(state.get("npv_retirements") or [])
        self.myopic_year_costs = state.get("myopic_year_costs") or {}
        self.master_diagnostics = state.get("master_diagnostics") or {}
        self._plan_budget_investment = dict(state.get("plan_budget_investment") or {})
        self._plan_re_share = dict(state.get("plan_re_share") or {})
        self._master_plan = (mp["investments"], mp["retirements"],
                             mp["cumulative_caps"], mp["re_targets"])
        return self._master_plan

    def _restore_dispatch_state(self, state: dict) -> None:
        """The carry-over of the last year a dispatch-phase checkpoint lists."""
        self.state.boundary_conditions = state.get("boundary_conditions") or {}
        self._dispatch_re_share = dict(state.get("dispatch_re_share") or {})
        pe = state.get("primary_energy_capacities")
        if pe:
            self.state.primary_energy_capacities = pe

    def _write_npv_retirements(self, path: Optional[Path]) -> None:
        """Write the NPV-based retirements to the results file, group
        ``npv_retirements`` (only when the system's ``npv_retirement`` is on):
        one entry per retired unit location with its kind, key, name, index
        (0-based, in the system's generators or batteries, as the
        ``retirement_gen_{index}`` attributes), node, the year it is out of
        service from, its NPV ($), the round that retired it, its configured
        MW there and that MW's share of the unit."""
        if path is None or not getattr(self.master_system, "npv_retirement", False):
            return
        import h5py

        recs = self._npv_retirements
        with h5py.File(path, "a") as f:
            if "npv_retirements" in f:
                del f["npv_retirements"]
            grp = f.create_group("npv_retirements")
            grp.attrs["description"] = (
                "Existing units retired for the whole horizon because their NPV "
                "in the master's plan was below npv_retirement_threshold")
            grp.attrs["threshold"] = float(getattr(
                self.master_system, "npv_retirement_threshold", 0.0))
            grp.attrs["max_iterations"] = int(getattr(
                self.master_system, "npv_retirement_max_iterations", 5))
            str_dt = h5py.string_dtype()
            for col in ("kind", "key", "name"):
                grp.create_dataset(col, data=[str(r[col]) for r in recs], dtype=str_dt)
            for col in ("index", "node", "year", "iteration"):
                grp.create_dataset(col, data=np.array([int(r[col]) for r in recs], dtype=np.int64))
            for col in ("npv", "capacity_mw", "share"):
                grp.create_dataset(col, data=np.array([float(r[col]) for r in recs], dtype=float))
            grp["npv"].attrs["units"] = "$"
            grp["capacity_mw"].attrs["units"] = "MW"

    def _retired_share(self, gen_idx: int, flags, year: Optional[int] = None) -> float:
        """Share of existing master generator *gen_idx* (0-based) retired.

        *flags* is its share in service per master location (1 within its
        lifetime; past it, the share the master keeps by life extension, 0
        when it retires it), per bus on a bus-level master. With *year*, the
        nodes where the NPV-based retirement retired it by then
        (``self._npv_retirements``) are retired in full. Each
        node is retired as far as its locations are, weighted by the unit's
        ``rated_power`` there; a unit without capacity takes the plain share
        of retired nodes.
        """
        vals = np.atleast_1d(np.asarray(flags, dtype=float))
        base = self.master_system
        n = base.num_nodes
        retired = np.zeros(n)
        for i, status in enumerate(vals):
            node = self._master_index_node(i)
            if 0 <= node < n:
                retired[node] = max(retired[node], 1.0 - status)
        if year is not None:
            for r in self._npv_retirements:
                if (r["kind"] == "generator" and r["index"] == gen_idx
                        and r["year"] <= year and 0 <= r["node"] < n):
                    retired[r["node"]] = 1.0
        gens = list(base.generators.values())
        rated = (np.array(_per_node_list(gens[gen_idx].rated_power, n), dtype=float)
                 if 0 <= gen_idx < len(gens) else np.zeros(n))
        if rated.sum() > 0:
            return float((retired * rated).sum() / rated.sum())
        return float(retired.mean()) if n else 0.0

    def _log_master_problem_details(
        self,
        result: dict,
        years_range: list[int],
    ) -> None:
        """
        Log detailed investment and retirement information from master problem.

        Displays tables with:
        - Nodes in ROWS, Technologies in COLUMNS (inverted format)
        - Demand and RE target summary table per year
        - Separate tables for each system in multi-system mode

        Args:
            result: Solution dictionary from master problem
            years_range: List of planning years
        """
        from rich.table import Table

        solution = result.get('solution', {})
        gen_life_ext = result.get('gen_life_extension', {})

        gen_names = self._gen_names
        bat_names = self._bat_names
        num_nodes = self._num_nodes
        system_name = self.system_name

        # Get rated power/capacity for converting retirement fractions to MW/MWh
        gen_rated = np.zeros((len(gen_names), num_nodes))
        bat_rated_pow = np.zeros((len(bat_names), num_nodes))
        bat_rated_cap = np.zeros((len(bat_names), num_nodes))

        for g, (key, gen) in enumerate(self.primary_system.generators.items()):
            rated = gen.rated_power if hasattr(gen, 'rated_power') else []
            for n in range(min(len(rated), num_nodes)):
                gen_rated[g, n] = rated[n]

        for b, (key, bat) in enumerate(self.primary_system.batteries.items()):
            rated_p = bat.rated_power if hasattr(bat, 'rated_power') else []
            rated_c = bat.capacity if hasattr(bat, 'capacity') else []
            for n in range(min(len(rated_p), num_nodes)):
                bat_rated_pow[b, n] = rated_p[n]
            for n in range(min(len(rated_c), num_nodes)):
                bat_rated_cap[b, n] = rated_c[n]

        # Per-node investment accumulators. Investments are per candidate
        # technology (not per existing unit); the master's last index is a
        # bus on a bus-level master, summed onto its node here.
        tech_names = [t.name or k for k, t in self.master_system.technologies.items()]
        bat_tech_names = [t.name or k
                          for k, t in self.master_system.battery_technologies.items()]
        master_node = self._master_index_node
        gen_inv = np.zeros((len(tech_names), num_nodes))
        bat_inv_pow = np.zeros((len(bat_tech_names), num_nodes))
        bat_inv_cap = np.zeros((len(bat_tech_names), num_nodes))
        trans_inv = {}  # {(node, node), lower first: MW}
        gen_ret_frac = np.zeros((len(gen_names), num_nodes))  # Retirement fraction
        bat_ret_frac = np.zeros((len(bat_names), num_nodes))  # Retirement fraction

        for year in years_range:
            year_data = solution.get(year, {})

            # Technology investments: key = 'tech_investment_power_{t}_{n}'
            for key, value in year_data.get('tech_investment', {}).items():
                parts = key.split('_')
                if len(parts) >= 5:
                    t_idx, n_idx = int(parts[3]), master_node(int(parts[4]))
                    if 0 <= t_idx < len(tech_names) and 0 <= n_idx < num_nodes:
                        gen_inv[t_idx, n_idx] += float(value)

            # Battery technology power investments: key = 'bat_tech_investment_power_{bt}_{n}'
            for key, value in year_data.get('bat_tech_power_investment', {}).items():
                parts = key.split('_')
                if len(parts) >= 6:
                    bt_idx, n_idx = int(parts[4]), master_node(int(parts[5]))
                    if 0 <= bt_idx < len(bat_tech_names) and 0 <= n_idx < num_nodes:
                        bat_inv_pow[bt_idx, n_idx] += float(value)

            # Battery technology capacity investments: key = 'bat_tech_investment_capacity_{bt}_{n}'
            for key, value in year_data.get('bat_tech_capacity_investment', {}).items():
                parts = key.split('_')
                if len(parts) >= 6:
                    bt_idx, n_idx = int(parts[4]), master_node(int(parts[5]))
                    if 0 <= bt_idx < len(bat_tech_names) and 0 <= n_idx < num_nodes:
                        bat_inv_cap[bt_idx, n_idx] += float(value)

            # Transmission investments: key = 'transfer_investment_{i}_{j}'
            for key, value in year_data.get('transfer_investment', {}).items():
                parts = key.split('_')
                if len(parts) >= 4:
                    i_idx, j_idx = master_node(int(parts[2])), master_node(int(parts[3]))
                    link = (min(i_idx, j_idx), max(i_idx, j_idx))
                    trans_inv[link] = trans_inv.get(link, 0.0) + float(value)

            # Generator retirements from life extension data
            # FIXED: Use max instead of sum to count each retirement only ONCE
            # (life_ext is the share in service: 1 = kept, 0 = retired; the kept
            # share never grows again)
            y_idx = years_range.index(year)
            year_key = y_idx + 1  # Julia 1-based indexing
            if year_key in gen_life_ext:
                for gen_idx, node_values in gen_life_ext[year_key].items():
                    gen_idx_int = int(gen_idx) - 1
                    if 0 <= gen_idx_int < len(gen_names):
                        if hasattr(node_values, '__len__'):
                            arr = np.array(node_values, dtype=float)
                            for i, status in enumerate(arr):
                                n = master_node(i)
                                retired = 1.0 - status
                                if retired > 0 and 0 <= n < num_nodes:
                                    gen_ret_frac[gen_idx_int, n] = max(gen_ret_frac[gen_idx_int, n], retired)
                        else:
                            retired = 1.0 - float(node_values)
                            if retired > 0:
                                gen_ret_frac[gen_idx_int, 0] = max(gen_ret_frac[gen_idx_int, 0], retired)

            # Battery retirements from life extension data
            # FIXED: Use max instead of sum to count each retirement only ONCE
            bat_life_ext = result.get('bat_life_extension', {})
            if year_key in bat_life_ext:
                for bat_idx, node_values in bat_life_ext[year_key].items():
                    bat_idx_int = int(bat_idx) - 1
                    if 0 <= bat_idx_int < len(bat_names):
                        if hasattr(node_values, '__len__'):
                            arr = np.array(node_values, dtype=float)
                            for i, status in enumerate(arr):
                                n = master_node(i)
                                retired = 1.0 - status
                                if retired > 0 and 0 <= n < num_nodes:
                                    bat_ret_frac[bat_idx_int, n] = max(bat_ret_frac[bat_idx_int, n], retired)
                        else:
                            retired = 1.0 - float(node_values)
                            if retired > 0:
                                bat_ret_frac[bat_idx_int, 0] = max(bat_ret_frac[bat_idx_int, 0], retired)

        # Convert retirement fractions to MW/MWh
        gen_ret_mw = gen_ret_frac * gen_rated
        bat_ret_mw = bat_ret_frac * bat_rated_pow
        bat_ret_mwh = bat_ret_frac * bat_rated_cap

        # Transmission investment at each node: the MW gained by the
        # corridors that end there, so a corridor counts at both its nodes
        trans_per_node = np.zeros(num_nodes)
        for (i, j), power in trans_inv.items():
            if power > 0.1 and i != j:
                for n in (i, j):
                    if 0 <= n < num_nodes:
                        trans_per_node[n] += power
        trans_total = sum(power for (i, j), power in trans_inv.items()
                          if power > 0.1 and i != j)

        has_gen_inv = np.any(gen_inv > 0.1)
        has_bat_inv = np.any(bat_inv_pow > 0.1) or np.any(bat_inv_cap > 0.1)
        has_trans_inv = any(v > 0.1 for v in trans_inv.values())
        has_gen_ret = np.any(gen_ret_mw > 0.1)
        has_bat_ret = np.any(bat_ret_mw > 0.1) or np.any(bat_ret_mwh > 0.1)

        # =======================================================================
        # DEMAND AND RE TARGET TABLE (Years in rows)
        # =======================================================================
        console.print(f"\n[bold cyan]═══ SYSTEM: {system_name.upper()} ═══[/bold cyan]")

        # Get demand and RE target info
        # Use stored demand data from run() method
        hours_per_year = HOURS_STD_YEAR

        # Get first year base demand
        if hasattr(self, '_base_demand') and self._base_demand is not None:
            first_year_base = self._base_demand[:min(hours_per_year, len(self._base_demand))]
            annual_base_demand = np.sum(first_year_base)
            logger.debug(f"First year base demand: {annual_base_demand:.0f} MWh "
                       f"({annual_base_demand/1000:.1f} GWh)")
        else:
            annual_base_demand = 0
            logger.warning("Logging: No base demand found in self._base_demand")

        # Get EV demand from stored EV data (already has S-curve growth)
        if hasattr(self, '_ev_demand') and self._ev_demand is not None:
            first_year_ev = self._ev_demand[:min(hours_per_year, len(self._ev_demand))]
            ev_first_year_demand = np.sum(first_year_ev)
            logger.debug(f"First year EV demand: {ev_first_year_demand:.0f} MWh")
        else:
            ev_first_year_demand = 0

        # demand_growth is not used anymore - EV growth is embedded in profiles
        demand_growth = 0.0  # Base demand doesn't grow, only EV demand grows via S-curve

        # Initial RE penetration from existing capacity
        first_year_demand = self._base_demand[:min(hours_per_year, len(self._base_demand))]
        re_target_initial = self._calculate_initial_re_penetration(first_year_demand)
        logger.debug(f"RE target table: initial share {re_target_initial:.2%}")

        demand_table = Table(title=f"Demand & RE Target Summary - {system_name}", show_header=True, title_style="bold blue")
        demand_table.add_column("Year", style="bold", justify="center")
        demand_table.add_column("Base Demand (GWh)", justify="right")
        demand_table.add_column("EV Demand (GWh)", justify="right")
        demand_table.add_column("Total Demand (GWh)", justify="right")

        # The RE targets the master had (RE-1); a merged run has one path per
        # system, each to its own targets
        ranges = getattr(self, "_master_re_ranges", None) or []
        re_paths = dict(zip(
            [f"RE Target {rng[0]} (%)" for rng in ranges] or ["RE Target (%)"],
            self._re_target_paths(years_range, ranges, re_target_initial)))
        for column in re_paths:
            demand_table.add_column(column, justify="right")
        for y_idx, year in enumerate(years_range):
            # Extract actual demand for this year from stored arrays
            start_h = y_idx * hours_per_year
            end_h = min(start_h + hours_per_year,
                       len(self._base_demand) if hasattr(self, '_base_demand') and self._base_demand is not None else 0)

            if hasattr(self, '_base_demand') and self._base_demand is not None and end_h > start_h:
                year_base = self._base_demand[start_h:end_h]
                base_dem_gwh = np.sum(year_base) / 1000.0
            else:
                base_dem_gwh = annual_base_demand / 1000.0

            if hasattr(self, '_ev_demand') and self._ev_demand is not None and end_h > start_h:
                year_ev = self._ev_demand[start_h:end_h]
                ev_dem_gwh = np.sum(year_ev) / 1000.0
            else:
                ev_dem_gwh = 0.0

            total_dem_gwh = base_dem_gwh + ev_dem_gwh

            demand_table.add_row(
                str(year),
                f"{base_dem_gwh:,.1f}",
                f"{ev_dem_gwh:,.1f}" if ev_dem_gwh > 0.01 else "-",
                f"{total_dem_gwh:,.1f}",
                *(f"{path[y_idx] * 100:.1f}%" if path[y_idx] > 0 else "-"
                  for path in re_paths.values())
            )

        console.print(demand_table)

        # =======================================================================
        # INVESTMENTS TABLE (Nodes in ROWS, Technologies in COLUMNS)
        # =======================================================================
        console.print(f"\n[bold cyan]Investment/Retirement Summary - {system_name}[/bold cyan]")

        if has_gen_inv or has_bat_inv or has_trans_inv:
            # Collect technologies with investments
            inv_gen_indices = [g for g in range(len(tech_names)) if np.any(gen_inv[g] > 0.1)]
            inv_bat_indices = [b for b in range(len(bat_tech_names)) if np.any(bat_inv_pow[b] > 0.1) or np.any(bat_inv_cap[b] > 0.1)]

            table = Table(title=f"Investments - {system_name}", show_header=True, title_style="bold green")
            table.add_column("Node", style="bold")

            # Add generator columns
            for g in inv_gen_indices:
                table.add_column(f"[green]{tech_names[g]}[/green] (MW)", justify="right")

            # Add battery columns (MW and MWh)
            for b in inv_bat_indices:
                table.add_column(f"[blue]{bat_tech_names[b]}[/blue] (MW)", justify="right")
                table.add_column(f"[blue]{bat_tech_names[b]}[/blue] (MWh)", justify="right")

            # Add transmission column if exists
            if has_trans_inv:
                table.add_column("[yellow]Trans[/yellow] (MW)", justify="right")

            # Add rows for each node
            for n in range(num_nodes):
                row = [f"Node {n}"]

                # Generator investments for this node
                for g in inv_gen_indices:
                    v = gen_inv[g, n]
                    row.append(f"{v:,.0f}" if v > 0.1 else "-")

                # Battery investments for this node
                for b in inv_bat_indices:
                    p, e = bat_inv_pow[b, n], bat_inv_cap[b, n]
                    row.append(f"{p:,.0f}" if p > 0.1 else "-")
                    row.append(f"{e:,.0f}" if e > 0.1 else "-")

                # Transmission for this node
                if has_trans_inv:
                    v = trans_per_node[n]
                    row.append(f"{v:,.0f}" if v > 0.1 else "-")

                table.add_row(*row)

            # Add TOTAL row
            table.add_section()
            total_row = ["[bold]TOTAL[/bold]"]
            for g in inv_gen_indices:
                total_row.append(f"[bold]{np.sum(gen_inv[g]):,.0f}[/bold]")
            for b in inv_bat_indices:
                total_row.append(f"[bold]{np.sum(bat_inv_pow[b]):,.0f}[/bold]")
                total_row.append(f"[bold]{np.sum(bat_inv_cap[b]):,.0f}[/bold]")
            if has_trans_inv:
                total_row.append(f"[bold]{trans_total:,.0f}[/bold]")
            table.add_row(*total_row)

            console.print(table)

            # Log to file
            for g in inv_gen_indices:
                logger.debug(f"GEN_INV | {system_name} | {tech_names[g]}: " + " | ".join(
                    f"N{n}={gen_inv[g, n]:,.0f}MW" for n in range(num_nodes)))
            for b in inv_bat_indices:
                logger.debug(f"BAT_INV | {system_name} | {bat_tech_names[b]}: " + " | ".join(
                    f"N{n}={bat_inv_pow[b, n]:,.0f}MW/{bat_inv_cap[b, n]:,.0f}MWh" for n in range(num_nodes)))
            for (i, j), power in sorted(trans_inv.items()):
                if power > 0.1:
                    logger.debug(f"TRANS_INV | {system_name} | {i}–{j}: {power:.0f} MW")
        else:
            console.print("[dim]No investments[/dim]")

        # =======================================================================
        # RETIREMENTS TABLE (Nodes in ROWS, Technologies in COLUMNS)
        # =======================================================================
        if has_gen_ret or has_bat_ret:
            # Collect technologies with retirements
            ret_gen_indices = [g for g in range(len(gen_names)) if np.any(gen_ret_mw[g] > 0.1)]
            ret_bat_indices = [b for b in range(len(bat_names)) if np.any(bat_ret_mw[b] > 0.1) or np.any(bat_ret_mwh[b] > 0.1)]

            table = Table(title=f"Retirements - {system_name}", show_header=True, title_style="bold red")
            table.add_column("Node", style="bold")

            # Add generator columns
            for g in ret_gen_indices:
                table.add_column(f"[red]{gen_names[g]}[/red] (MW)", justify="right")

            # Add battery columns
            for b in ret_bat_indices:
                table.add_column(f"[magenta]{bat_names[b]}[/magenta] (MW)", justify="right")
                table.add_column(f"[magenta]{bat_names[b]}[/magenta] (MWh)", justify="right")

            # Add rows for each node
            for n in range(num_nodes):
                row = [f"Node {n}"]

                for g in ret_gen_indices:
                    v = gen_ret_mw[g, n]
                    row.append(f"{v:,.0f}" if v > 0.1 else "-")

                for b in ret_bat_indices:
                    p, e = bat_ret_mw[b, n], bat_ret_mwh[b, n]
                    row.append(f"{p:,.0f}" if p > 0.1 else "-")
                    row.append(f"{e:,.0f}" if e > 0.1 else "-")

                table.add_row(*row)

            # Add TOTAL row
            table.add_section()
            total_row = ["[bold]TOTAL[/bold]"]
            for g in ret_gen_indices:
                total_row.append(f"[bold]{np.sum(gen_ret_mw[g]):,.0f}[/bold]")
            for b in ret_bat_indices:
                total_row.append(f"[bold]{np.sum(bat_ret_mw[b]):,.0f}[/bold]")
                total_row.append(f"[bold]{np.sum(bat_ret_mwh[b]):,.0f}[/bold]")
            table.add_row(*total_row)

            console.print(table)

            # Log to file
            for g in ret_gen_indices:
                logger.debug(f"GEN_RET | {system_name} | {gen_names[g]}: " + " | ".join(
                    f"N{n}={gen_ret_mw[g, n]:,.0f}MW" for n in range(num_nodes)))
            for b in ret_bat_indices:
                logger.debug(f"BAT_RET | {system_name} | {bat_names[b]}: " + " | ".join(
                    f"N{n}={bat_ret_mw[b, n]:,.0f}MW/{bat_ret_mwh[b, n]:,.0f}MWh" for n in range(num_nodes)))
        else:
            console.print("[dim]No retirements[/dim]")

        console.print()

    def _has_reservoir(self, year: int, units_config: Optional[dict]) -> bool:
        """Whether a unit dispatched this year has a reservoir."""
        def positive(values) -> bool:
            try:
                return any(float(v) > 0 for v in (values or []))
            except (TypeError, ValueError):
                return False

        generators = getattr(self._dispatch_system(year), "generators", None) or {}
        if any(positive(getattr(g, "reservoir_capacity", None)) for g in generators.values()):
            return True
        return any(isinstance(u, dict) and positive(u.get("reservoir_capacity"))
                   for u in (units_config or {}).values())

    def _mid_term_schedule(
        self,
        year: int,
        year_idx: int,
        demand: np.ndarray,
        year_rooftop: Optional[np.ndarray],
        num_nodes: int,
        boundary_conditions: dict,
        units_config: Optional[dict],
        re_penetration_target: Optional[float],
        resolution_hours: int,
        re_cap: Optional[list[tuple]] = None,
        windows: Optional[list[tuple[int, int]]] = None,
        operating_budget: Optional[tuple[float, Optional[float]]] = None,
    ) -> Optional[MidTermSchedule]:
        """What the windows of a year follow, from a mid-term scheduling run.

        Before the rolling windows, the year is solved once as a single
        linear program with perfect foresight, on steps of
        ``temporal.mid_term_resolution_hours`` (daily by default), without
        unit commitment, N-1 security or the fuel supply chain (Dispa-SET's
        mid-term scheduling). The windows take from it what no window can
        see by itself. Its reservoir levels: each window ends at or above
        the scheduled level of its last step, look-ahead included. With
        ``re_cap`` (per system, its nodes and the renewable energy the
        year's growth cap allows it, MWh), which the run holds over the
        whole year, the renewable energy of each of its steps: each window
        ends with at least the allowance the run keeps for the steps after
        it (``YearRECap``). And with ``operating_budget`` (the year's, $,
        and the price of a $ above it), which the run holds over the whole
        year too, what each of its steps spends: each window's committed
        steps end with at least the money the run spends after them
        (``YearStock``).

        ``demand`` and ``year_rooftop`` are the year's series at the
        dispatch's time step; each sector's demand is the net demand times
        its share, as in the windows. Each window holds the year's RE target
        over its own steps, look-ahead included; the run has those rows too
        (``windows``: each one's first step and the one after its last, steps
        of the dispatch), so its schedule leaves no window less renewable
        energy than the window's own target asks.

        Returns the :class:`MidTermSchedule`, or ``None`` when the run does
        not solve.
        """
        # The configured step in whole steps of the dispatch, never below
        # one; a horizon shorter than two of them keeps two steps
        configured = int(getattr(self.config.temporal, "mid_term_resolution_hours", 24))
        factor = max(1, int(round(configured / max(1, resolution_hours))))
        factor = max(1, min(factor, len(demand) // 2))
        step_hours = factor * max(1, resolution_hours)

        # Net demand as the windows see it: rooftop generation taken off
        net = np.asarray(demand, dtype=float)
        if year_rooftop is not None and len(year_rooftop) >= len(net):
            rooftop = np.asarray(year_rooftop[:len(net)], dtype=float)
            net = np.maximum(net - rooftop, 0.0)
        net = aggregate_to_resolution(net, target_hours=factor)
        steps = len(net)
        if steps < 2:
            return None
        sectoral = self._sectoral_of(net)

        ev_config_data = None
        if self._ev_charging_profiles is not None and self._v2g_availability_profiles is not None:
            ev_config_data = self._build_ev_config(
                year_idx, 0, steps * step_hours, resolution_hours=step_hours)

        # The year as one window starting from the year's own start state:
        # batteries end where they started, reservoirs are cyclic
        bc = dict(boundary_conditions)
        bc.pop('reservoir_level_end_min', None)
        bc['battery_soc_end_cyclic'] = True

        result = self._solve_window(
            year=year,
            window=0,
            demand=net,
            hours=steps,
            num_nodes=num_nodes,
            boundary_conditions=bc,
            units_config=units_config,
            sectoral_demand=sectoral,
            ev_config_data=ev_config_data,
            start_hour=0,
            rooftop_generation=None,
            re_penetration_target=re_penetration_target,
            keep_hours=steps,
            mid_term_step_hours=step_hours,
            re_cap=re_cap,
            re_target_ranges=mid_term_ranges(windows or [], factor, steps),
            operating_budget=None if operating_budget is None else operating_budget[0],
            operating_budget_price=None if operating_budget is None else operating_budget[1],
        )
        if result is None:
            return None
        levels = result.get("reservoir_level")
        if levels is None or getattr(levels, "ndim", 0) != 3 or levels.shape[-1] < steps + 1:
            levels = None
        else:
            levels = np.asarray(levels, dtype=float)[..., :steps + 1]
        return MidTermSchedule(step_hours=step_hours, steps=steps, levels=levels,
                               re_energy=result.get("re_cap_profile") if re_cap else None,
                               spend=result.get("operating_spend_profile"))

    def _warn_short_overlap(self, overlap_hours: int) -> None:
        """Warn once when storage dispatch is myopic because the look-ahead is short.

        Stored energy has no value at the end of a window, so a window whose
        look-ahead does not reach the next daily peak will not charge for it.
        """
        if getattr(self, "_short_overlap_warned", False):
            return
        sys = self.primary_system
        has_storage = bool(sys.batteries) or bool(getattr(sys, "battery_technologies", None)) or any(
            any(c > 0 for c in (getattr(g, "reservoir_capacity", None) or []))
            for g in sys.generators.values()
        )
        if not has_storage:
            return
        self._short_overlap_warned = True
        logger.warning(
            f"Rolling-horizon overlap is {overlap_hours} h (< 24 h) and the system has storage. "
            "Each window only sees that far past its kept hours, so storage may not charge "
            "for a peak just beyond it; set temporal.overlap_hours to 24 or more."
        )

    @staticmethod
    def _warn_operating_budget_excess(year: int, budget: float, breakdown: dict,
                                      load_shed_mwh: float,
                                      source: str = "max_annual_operating_cost") -> None:
        """One warning when the year's dispatch spent more than its operating
        budget (*source*: ``max_annual_operating_cost``, or what the plan's
        investment left of ``max_annual_investment``): the excess, its
        penalty and the year's unserved energy."""
        excess = breakdown.get("operating_budget_excess", 0.0)
        if excess <= 1e-6 * max(budget, 1.0):
            return
        what = ("max_annual_operating_cost" if source == "max_annual_operating_cost"
                else "what the plan's investment left of max_annual_investment")
        logger.warning(
            f"Year {year}: the dispatch spent {excess / 1e6:,.3f} M$ above "
            f"{what} ({budget / 1e6:,.3f} M$), penalised "
            f"{breakdown.get('operating_budget_penalty', 0.0) / 1e6:,.3f} M$; "
            f"unserved energy {load_shed_mwh:,.1f} MWh. The budget does not cover "
            "the fuel, maintenance and fixed O&M the year needs.")

    def _run_operational_dispatch(
        self,
        year: int,
        year_idx: int,
        num_years: int,
        demand: np.ndarray,
        hours: int,
        num_nodes: int,
        units_config: Optional[dict] = None,
        re_penetration_target: Optional[float] = None,
        re_caps: Optional[list[RECap]] = None,
    ) -> YearResults:
        """
        Run operational dispatch using rolling horizon.

        Args:
            re_penetration_target: Year-specific RE target (0-1), from the
                development master's trajectory. None or 0: no RE-penetration
                constraint (operations modes).
            re_caps: The growth cap of each system's renewable share in the
                year (``_dispatch_re_caps``); None or empty: no cap.

        Returns:
            YearResults for this year
        """
        logger.debug("Running operational dispatch...")

        temporal = self.config.temporal
        resolution_hours = getattr(temporal, 'resolution_hours', 1)
        rolling_hours = temporal.rolling_horizon_hours
        overlap = temporal.overlap_hours

        # Aggregate demand to configured temporal resolution using MEAN (not MAX).
        # MEAN preserves energy balance: sum(mean_demand × Δt) == sum(hourly_demand × 1h).
        # MAX is only used for MasterProblem strategic capacity planning.
        # Matches legacy main.py line 1718.
        if temporal.use_rolling_horizon and overlap < 24:
            self._warn_short_overlap(overlap)

        if resolution_hours > 1:
            demand = aggregate_to_resolution(demand, target_hours=resolution_hours)
            hours = len(demand)
            # Convert rolling horizon parameters to aggregated timesteps
            rolling_hours = max(1, rolling_hours // resolution_hours)
            overlap = overlap // resolution_hours
            logger.debug(
                f"Temporal aggregation: resolution={resolution_hours}h, "
                f"{hours} timesteps/year, window={rolling_hours} steps, overlap={overlap} steps"
            )

        if not temporal.use_rolling_horizon:
            rolling_hours = hours
            overlap = 0
        # Step rounding can make the overlap reach the window; keep at least one kept step.
        overlap = min(overlap, rolling_hours - 1)

        # Calculate number of windows.
        # Use ceiling division so the last window always reaches the end of the year.
        # With floor division, the final (hours % effective_hours) timesteps at the
        # end of the year were never dispatched, causing gen_output to be shorter than
        # the demand array and producing a 1-month-per-year temporal misalignment in charts.
        effective_hours = rolling_hours - overlap
        num_windows = max(1, (hours - overlap + effective_hours - 1) // effective_hours)

        logger.debug(f"Rolling horizon: {num_windows} windows of {rolling_hours} steps")

        # Collect results across windows
        all_gen_output = []
        all_gen_status = []
        all_gen_startup = []
        all_curtailment = []
        all_bat_charge = []
        all_bat_discharge = []
        all_bat_soc = []
        all_reserve_static = []
        all_reserve_dynamic = []
        all_loss_reserve_static = []
        all_loss_reserve_dynamic = []
        all_load_shed = []
        all_unattached_shed = []
        all_co2_emissions = []
        all_prices = []
        all_voltage_angle = []
        all_voltage_magnitude = []
        all_reactive_generation = []
        all_ac_power_flow = []
        all_power_flow = []
        all_line_losses = []
        all_bat_spillage = []
        all_ev_charging = []
        all_ev_v2g = []
        all_ev_soc = []
        all_ev_loss = []
        all_loss_of_inertia = []
        all_reservoir_level = []
        all_reservoir_spillage = []
        all_reservoir_pump = []
        all_electrolyzer_power = []
        all_electrolyzer_h2 = []
        all_pe_results: list[dict] = []
        all_n1_gen_duals = []
        all_n1_binding: list[str] = []
        all_n1_trans_duals: list[dict] = []
        total_n1_security_cost = 0.0
        total_objective = 0.0
        total_solve_time = 0.0
        total_load_shed = 0.0
        total_curtailment = 0.0
        total_re_generation = 0.0
        total_emissions = 0.0
        total_generation = 0.0
        total_demand_val = 0.0
        total_losses = 0.0
        window_loss_totals: list[dict] = []
        accumulated_cost_breakdown: dict[str, float] = {}
        feasible = True
        num_solved = 0
        # (committed steps, solved) of every window, in order: a failed
        # window's steps stay in the year's time axis as NaN
        window_slots: list[tuple[int, bool]] = []
        failed_windows: list[int] = []

        # Annual operating budget ($/yr: max_annual_operating_cost, or what
        # the plan's investment leaves of a budget that covers the operation
        # too), a stock the windows draw from: the year's mid-term schedule
        # says how much of it the rest of the year spends, and what the
        # committed steps spent is carried
        op_budget, op_budget_price, op_budget_source = (
            self._dispatch_operating_budget(year) or (None, None, ""))
        year_budget = None if op_budget is None else YearStock.over_steps(op_budget, len(demand))
        # The mid-term run has no fuel supply chain, whose purchases the
        # windows count: with it the windows share the budget by demand
        budget_in_schedule = (year_budget is not None
                              and not self._pe_enabled(self.primary_system))
        budget_scheduled = False
        if op_budget_source == "max_annual_investment":
            logger.info(
                f"Year {year}: operating budget of the dispatch {op_budget / 1e6:,.1f} M$, "
                f"what the plan's investment "
                f"({self._plan_budget_investment.get(year, 0.0) / 1e6:,.1f} M$) leaves of "
                f"max_annual_investment (budget_scope: total); each $ above it costs "
                f"{op_budget_price:g} $ (penalties.investment_budget_violation)")
        # Demand of the year from each step on (MW, summed over nodes)
        step_demand = np.asarray(demand, dtype=float).reshape(len(demand), -1).sum(axis=1)
        demand_from = np.concatenate([np.cumsum(step_demand[::-1])[::-1], [0.0]])

        # RE growth cap (max_annual_increment): the renewable energy each
        # system may use in the year, a stock the windows draw from; the
        # year's mid-term schedule says how much of it the rest of the year
        # needs, and what the committed steps used is carried
        year_caps = [YearRECap.of(cap, demand, resolution_hours) for cap in re_caps or []]

        boundary_conditions = self.state.boundary_conditions.copy()
        # Battery / generator / reservoir rosters can change between years
        # (new investments, retirements), so per-unit indexing from the prior
        # year cannot be safely reused. Reset all unit-indexed carry-over at
        # year boundary; chaining still works within the year across rolling
        # windows. PE fuel storage stays linked (named by fuel, not index).
        boundary_conditions.pop('battery_soc', None)
        boundary_conditions.pop('gen_status_before', None)
        boundary_conditions.pop('gen_output_prev', None)
        boundary_conditions.pop('battery_discharge_prev', None)
        boundary_conditions.pop('battery_charge_prev', None)
        boundary_conditions.pop('reservoir_level', None)
        # Battery SOC at the start of the year (battery × bus, MWh), from window 1.
        year_start_soc = None

        # Extract year-specific rooftop generation
        year_rooftop = None
        if self._rooftop_generation is not None:
            hours_per_year = HOURS_STD_YEAR
            rt_start = year_idx * hours_per_year
            rt_end = min(rt_start + hours_per_year, self._rooftop_generation.shape[0])
            if rt_end > rt_start:
                year_rooftop = self._rooftop_generation[rt_start:rt_end]
                # Aggregate rooftop generation to temporal resolution (MEAN for generation)
                if resolution_hours > 1:
                    year_rooftop = aggregate_to_resolution(
                        year_rooftop, target_hours=resolution_hours
                    )

        # What no rolling window sees, the year solved once does: the dry
        # season of a reservoir, and where the year's RE growth cap and its
        # operating budget are worth most. The windows follow the year's
        # mid-term schedule for the three
        reservoir_schedule = None
        has_reservoir = self._has_reservoir(year, units_config)
        if num_windows > 1 and (has_reservoir or year_caps or budget_in_schedule):
            if self._progress:
                self._progress.update(
                    self._progress.task_ids[0],
                    description=f"[cyan]Year {year}[/cyan] ({year_idx+1}/{num_years}) → mid-term schedule")
            mid_term_start = time.time()
            schedule = self._mid_term_schedule(
                year=year, year_idx=year_idx, demand=demand, year_rooftop=year_rooftop,
                num_nodes=num_nodes, boundary_conditions=boundary_conditions,
                units_config=units_config, re_penetration_target=re_penetration_target,
                resolution_hours=resolution_hours,
                re_cap=[(yc.cap.nodes, yc.allowance) for yc in year_caps] or None,
                windows=[(w * effective_hours, min(w * effective_hours + rolling_hours, hours))
                         for w in range(num_windows)],
                operating_budget=(op_budget, op_budget_price) if budget_in_schedule else None)
            total_solve_time += time.time() - mid_term_start
            levels = None if schedule is None else schedule.levels
            if levels is not None:
                reservoir_schedule = (levels, schedule.step_hours)
            steps_each = (1 if schedule is None else
                          max(1, int(round(schedule.step_hours / max(1, resolution_hours)))))
            cap_energy = None if schedule is None else schedule.re_energy
            if cap_energy is not None and len(cap_energy) == len(year_caps):
                for yc, energy in zip(year_caps, cap_energy):
                    yc.follow(energy, steps_each)
            else:
                cap_energy = None
            if (budget_in_schedule and schedule is not None and schedule.spend is not None
                    and len(schedule.spend) == schedule.steps):
                year_budget.follow(schedule.spend, steps_each)
                budget_scheduled = True
            unscheduled = []
            if has_reservoir and reservoir_schedule is None:
                unscheduled.append(
                    "The windows keep each reservoir cyclic: its level at the end of a "
                    "window within soc_end_tolerance of its level at the window's start.")
            if year_caps and cap_energy is None:
                unscheduled.append(
                    "The windows take the renewable energy of the RE growth cap in "
                    "their order: nothing of it is kept for the rest of the year.")
            if budget_in_schedule and not budget_scheduled:
                unscheduled.append(
                    "The windows share the operating budget by their demand.")
            if unscheduled:
                logger.warning(
                    f"Year {year}: the mid-term schedule "
                    f"{'did not solve' if schedule is None else 'is incomplete'}. "
                    + " ".join(unscheduled))
            if schedule is not None:
                logger.info(
                    f"Year {year}: mid-term schedule solved in "
                    f"{time.time() - mid_term_start:.1f} s "
                    f"({schedule.steps} steps of {schedule.step_hours} h)")

        # Update window progress bar
        if self._progress and len(self._progress.task_ids) > 1:
            wt = self._progress.task_ids[1]
            self._progress.update(wt, completed=0, total=num_windows, visible=True,
                                  description=f"[dim]Year {year} windows[/dim]")

        for window in range(num_windows):
            start_hour = window * effective_hours
            end_hour = min(start_hour + rolling_hours, hours)

            # Update progress display
            if self._progress:
                self._progress.update(
                    self._progress.task_ids[0],
                    description=f"[cyan]Year {year}[/cyan] ({year_idx+1}/{num_years}) → Window {window+1}/{num_windows}"
                )

            logger.debug(f"Window {window+1}/{num_windows}: steps {start_hour}-{end_hour} ({start_hour*resolution_hours}h-{end_hour*resolution_hours}h)")

            # Diagnostic: log generator capacities for first window
            if window == 0 and units_config:
                for ukey, udata in units_config.items():
                    if udata.get("_type") != "battery" and udata.get("type") != "Storage":
                        rated = udata.get("rated_power", [])
                        name = udata.get("name", ukey)
                        logger.debug(f"  UNIT_CAP W0 | {name} ({ukey}): rated_power={rated}")

            # Extract window demand
            window_demand = demand[start_hour:end_hour]

            # Behind-the-meter rooftop solar: subtract from demand before
            # passing to Julia.  Rooftop distributed generation reduces the
            # net demand seen by the grid; it is NOT dispatched by the operator.
            # This avoids multi-bus duplication issues where node-level rooftop
            # was incorrectly replicated to every bus in the DC-KCL balance.
            window_rooftop_raw = None
            if year_rooftop is not None and end_hour <= year_rooftop.shape[0]:
                window_rooftop_raw = year_rooftop[start_hour:end_hour]
                gross_demand = demand[start_hour:end_hour].copy()
                # Subtract rooftop from demand (cap at zero: excess is self-curtailed)
                window_demand = np.maximum(window_demand - window_rooftop_raw, 0.0)
                rooftop_curtailed = np.maximum(window_rooftop_raw - gross_demand, 0.0)
                rooftop_used = window_rooftop_raw - rooftop_curtailed
                if window == 0:
                    logger.debug(
                        f"  Rooftop behind-the-meter: gross_demand={np.sum(gross_demand):.1f}, "
                        f"rooftop={np.sum(window_rooftop_raw):.1f}, "
                        f"net_demand={np.sum(window_demand):.1f} MW×steps"
                    )

            # Each sector's part of the net demand
            window_sectoral = self._sectoral_of(window_demand)

            # Build EV config for this window (if EV data available)
            # EV profiles are stored at hourly resolution, so convert back to hourly indices
            ev_config_data = None
            if self._ev_charging_profiles is not None and self._v2g_availability_profiles is not None:
                ev_start_hourly = start_hour * resolution_hours
                ev_window_hourly = (end_hour - start_hour) * resolution_hours
                ev_config_data = self._build_ev_config(
                    year_idx, ev_start_hourly, ev_window_hourly,
                    resolution_hours=resolution_hours,
                )

            # Hours committed from this window: all but the overlap tail,
            # except for the last window. The next window starts right after.
            is_last_window = (window == num_windows - 1)
            keep_hours = (end_hour - start_hour) if is_last_window else effective_hours

            # The year must not end with less stored energy than it started
            # with (the next year restarts from soc_initial): the last window
            # gets a soft floor at the year-start SOC.
            window_bc = boundary_conditions
            if is_last_window:
                window_bc = dict(boundary_conditions)
                if year_start_soc is not None:
                    window_bc['battery_soc_end_min'] = year_start_soc
                elif window == 0:
                    window_bc['battery_soc_end_cyclic'] = True

            # The reservoirs end the window (look-ahead included) at or
            # above the level the mid-term schedule has at that hour
            if reservoir_schedule is not None:
                if window_bc is boundary_conditions:
                    window_bc = dict(boundary_conditions)
                window_bc['reservoir_level_end_min'] = schedule_level_at(
                    reservoir_schedule[0], reservoir_schedule[1], end_hour * resolution_hours)

            window_budget = None
            kept_end = min(start_hour + keep_hours, hours)
            if budget_scheduled:
                # The committed steps end with at least the money the
                # year's schedule spends after them
                window_budget = year_budget.window(kept_end)
            elif year_budget is not None:
                window_budget = window_operating_budget(
                    year_budget.left, demand_from[start_hour] - demand_from[kept_end],
                    demand_from[start_hour])
            # The committed steps, and the window with its look-ahead, end
            # with at least the allowance the year's schedule keeps for the
            # steps after them
            window_re_cap = [(yc.cap.nodes, yc.window(kept_end),
                              yc.window(end_hour) if end_hour > kept_end else None)
                             for yc in year_caps] or None

            # Solve window
            # Pass start_hour in hourly units for adapter's availability cache slicing
            start_hour_hourly = start_hour * resolution_hours
            window_result = self._solve_window(
                year=year,
                window=window,
                demand=window_demand,  # NET demand (after rooftop subtraction)
                hours=end_hour - start_hour,
                num_nodes=num_nodes,
                boundary_conditions=window_bc,
                units_config=units_config,
                sectoral_demand=window_sectoral,
                ev_config_data=ev_config_data,
                start_hour=start_hour_hourly,
                rooftop_generation=None,  # Behind-the-meter: already in net demand
                re_penetration_target=re_penetration_target,
                keep_hours=keep_hours,
                operating_budget=window_budget,
                operating_budget_price=op_budget_price,
                re_cap=window_re_cap,
            )

            if window_result is None:
                logger.warning(f"Window {window+1} failed - marking year as infeasible")
                feasible = False
                boundary_conditions = _state_after_failed_window(
                    boundary_conditions, start_hour, keep_hours, self._pe_period_steps())
                window_slots.append((keep_hours, False))
                failed_windows.append(window + 1)
                # Keyed series and fuel results: NaN over the window's steps
                all_power_flow.append((None, keep_hours))
                all_ac_power_flow.append((None, keep_hours))
                all_n1_trans_duals.append((None, keep_hours))
                all_n1_gen_duals.append((None, keep_hours))
                all_pe_results.append((None, end_hour - start_hour, keep_hours))
                if self._progress and len(self._progress.task_ids) > 1:
                    self._progress.advance(self._progress.task_ids[1])
                # Early-abort guard: if the first 3 windows all failed, the
                # remaining 200+ windows will fail the same way (solver
                # incompatibility, missing data, malformed config). Continuing
                # leaves the user with "Simulation completed" + obj=$0 — a
                # silent-success UX that hides the real solver/model error.
                if num_solved == 0 and window >= 2:
                    raise RuntimeError(
                        f"Year {year}: the first {window + 1} operational "
                        f"windows all failed to solve. Check the log for the "
                        f"underlying error (typically 'not supported by the "
                        f"solver' for ACOPF formulations with non-conic "
                        f"solvers, or 'infeasible' for a malformed model)."
                    )
                continue

            num_solved += 1
            window_slots.append((keep_hours, True))
            if self._progress and len(self._progress.task_ids) > 1:
                self._progress.advance(self._progress.task_ids[1])

            if window == 0:
                first_soc = window_result.get("bat_soc")
                if first_soc is not None and getattr(first_soc, "ndim", 0) == 3:
                    year_start_soc = np.asarray(first_soc)[..., 0]

            # Update boundary conditions for next window
            if window_result.get("boundary_conditions"):
                boundary_conditions = window_result["boundary_conditions"]

            def _trim(arr, keep_h):
                """Trim overlap hours from the time axis (last axis)."""
                if arr is None:
                    return None
                if arr.ndim == 1:
                    return arr[:keep_h]
                else:
                    return arr[..., :keep_h]

            # Accumulate scalar results. The window's objective, totals and
            # cost breakdown already cover only its committed steps
            # (_solve_window extracts them with keep_hours).
            total_solve_time += window_result.get("solve_time", 0.0)
            # The window's renewable generation: its RE share × its
            # generation, both over the committed steps
            total_re_generation += (window_result.get("re_penetration", 0.0)
                                    * window_result.get("total_generation", 0.0))
            total_objective += window_result.get("objective", 0.0)
            total_load_shed += window_result.get("load_shed_total", 0.0)
            total_curtailment += window_result.get("total_curtailment", 0.0)
            total_emissions += window_result.get("total_co2", 0.0)
            total_generation += window_result.get("total_generation", 0.0)
            total_demand_val += window_result.get("total_demand", 0.0)
            total_losses += window_result.get("total_losses", 0.0) or 0.0
            if isinstance(window_result.get("loss_totals"), dict):
                window_loss_totals.append(window_result["loss_totals"])

            wbd = window_result.get("cost_breakdown")
            if wbd:
                for k, v in wbd.items():
                    accumulated_cost_breakdown[k] = accumulated_cost_breakdown.get(k, 0.0) + v
            if year_budget is not None:
                # What the window spent within its budget: the excess is
                # already penalised and leaves the later windows' part alone
                year_budget.take(operating_spend(wbd),
                                 (wbd or {}).get("operating_budget_excess", 0.0))
            for yc, (energy, over) in zip(year_caps, window_result.get("re_cap_values") or []):
                yc.take(energy, over)

            # Collect array results (trimmed to remove overlap hours)
            if window_result.get("gen_output") is not None:
                all_gen_output.append(_trim(window_result["gen_output"], keep_hours))
            if window_result.get("gen_status") is not None:
                all_gen_status.append(_trim(window_result["gen_status"], keep_hours))
            if window_result.get("gen_startup") is not None:
                all_gen_startup.append(_trim(window_result["gen_startup"], keep_hours))
            if window_result.get("curtailment") is not None:
                all_curtailment.append(_trim(window_result["curtailment"], keep_hours))
            if window_result.get("bat_charge") is not None:
                all_bat_charge.append(_trim(window_result["bat_charge"], keep_hours))
            if window_result.get("bat_discharge") is not None:
                all_bat_discharge.append(_trim(window_result["bat_discharge"], keep_hours))
            if window_result.get("bat_soc") is not None:
                all_bat_soc.append(_trim(window_result["bat_soc"], keep_hours))
            if window_result.get("reserve_static") is not None:
                all_reserve_static.append(_trim(window_result["reserve_static"], keep_hours))
            if window_result.get("reserve_dynamic") is not None:
                all_reserve_dynamic.append(_trim(window_result["reserve_dynamic"], keep_hours))
            if window_result.get("loss_of_reserve_static") is not None:
                all_loss_reserve_static.append(_trim(window_result["loss_of_reserve_static"], keep_hours))
            if window_result.get("loss_of_reserve_dynamic") is not None:
                all_loss_reserve_dynamic.append(_trim(window_result["loss_of_reserve_dynamic"], keep_hours))
            if window_result.get("load_shed") is not None:
                all_load_shed.append(_trim(window_result["load_shed"], keep_hours))
            if window_result.get("line_losses") is not None:
                all_line_losses.append(_trim(window_result["line_losses"], keep_hours))
            if window_result.get("unattached_load_shed") is not None:
                all_unattached_shed.append(_trim(window_result["unattached_load_shed"], keep_hours))
            if window_result.get("co2_emissions") is not None:
                all_co2_emissions.append(_trim(window_result["co2_emissions"], keep_hours))
            if window_result.get("energy_prices") is not None:
                all_prices.append(_trim(window_result["energy_prices"], keep_hours))
            if window_result.get("voltage_angle") is not None:
                all_voltage_angle.append(_trim(window_result["voltage_angle"], keep_hours))
            if window_result.get("voltage_magnitude") is not None:
                all_voltage_magnitude.append(
                    _trim(window_result["voltage_magnitude"], keep_hours))
            if window_result.get("reactive_generation") is not None:
                all_reactive_generation.append(
                    _trim(window_result["reactive_generation"], keep_hours))
            # Keyed series (power flow, N-1 duals) keep
            # only the committed steps too, with keys aligned across windows.
            all_power_flow.append((window_result.get("power_flow") or {}, keep_hours))
            all_ac_power_flow.append((window_result.get("ac_power_flow"), keep_hours))
            if window_result.get("bat_spillage") is not None:
                all_bat_spillage.append(_trim(window_result["bat_spillage"], keep_hours))
            if window_result.get("ev_charging") is not None:
                all_ev_charging.append(_trim(window_result["ev_charging"], keep_hours))
            if window_result.get("ev_v2g") is not None:
                all_ev_v2g.append(_trim(window_result["ev_v2g"], keep_hours))
            if window_result.get("ev_soc") is not None:
                all_ev_soc.append(_trim(window_result["ev_soc"], keep_hours))
            if window_result.get("ev_loss") is not None:
                all_ev_loss.append(_trim(window_result["ev_loss"], keep_hours))
            if window_result.get("loss_of_inertia") is not None:
                all_loss_of_inertia.append(_trim(window_result["loss_of_inertia"], keep_hours))
            if window_result.get("reservoir_level") is not None:
                all_reservoir_level.append(_trim(window_result["reservoir_level"], keep_hours))
            if window_result.get("reservoir_spillage") is not None:
                all_reservoir_spillage.append(_trim(window_result["reservoir_spillage"], keep_hours))
            if window_result.get("reservoir_pump") is not None:
                all_reservoir_pump.append(_trim(window_result["reservoir_pump"], keep_hours))
            if window_result.get("electrolyzer_power") is not None:
                all_electrolyzer_power.append(_trim(window_result["electrolyzer_power"], keep_hours))
                all_electrolyzer_h2.append(_trim(window_result["electrolyzer_h2"], keep_hours))
            if window_result.get("primary_energy") is not None:
                all_pe_results.append(
                    (window_result["primary_energy"], end_hour - start_hour, keep_hours))
            # N-1 security results
            # A window without binding N-1 duals returns None: zero-fill it.
            all_n1_gen_duals.append((
                {"d": window_result["n1_gen_reserve_duals"]}
                if window_result.get("n1_gen_reserve_duals") is not None else {},
                keep_hours,
            ))
            if window_result.get("n1_binding_contingencies") is not None:
                for bc in window_result["n1_binding_contingencies"]:
                    if bc not in all_n1_binding:
                        all_n1_binding.append(bc)
            all_n1_trans_duals.append((window_result.get("n1_trans_reserve_duals") or {}, keep_hours))
            # Over the committed steps, like the objective (extract_solution)
            total_n1_security_cost += window_result.get("n1_security_cost") or 0.0

        # No window solved: the whole year produced no dispatch. Surface the
        # underlying solver/model error instead of exporting an empty result
        # and reporting "Simulation completed" with objective=$0. This covers
        # the single-/few-window case the in-loop early-abort guard (which only
        # fires at window >= 2) cannot reach — e.g. UC mode with one 24h window
        # whose solve failed because the requested solver is unavailable.
        if num_solved == 0:
            raise RuntimeError(
                f"Year {year}: all {num_windows} operational window(s) failed "
                f"to solve — no dispatch was produced. See the 'Window N failed' "
                f"error above for the root cause (commonly: the requested solver "
                f"is not installed/licensed, or the model is infeasible)."
            )

        # Update state boundary conditions for next year
        self.state.boundary_conditions = boundary_conditions

        if op_budget is not None:
            self._warn_operating_budget_excess(year, op_budget, accumulated_cost_breakdown,
                                               total_load_shed, op_budget_source)
        for yc in year_caps:
            of = f" of {yc.cap.system}" if len(year_caps) > 1 else ""
            logger.info(
                f"Year {year} RE growth cap{of}: renewable generation at most "
                f"{yc.cap.share:.1%} of demand ({yc.cap.anchor:.1%} the year before, in the "
                f"{'dispatch' if yc.cap.anchor_from == 'dispatch' else 'plan'}, "
                f"+ {yc.cap.share - yc.cap.anchor:.1%}); the dispatch reached {yc.reached:.1%}")
            if yc.over > 1e-6 * max(yc.allowance, 1.0):
                logger.warning(
                    f"Year {year}{of}: {yc.over:,.0f} MWh of renewable energy above the "
                    "growth cap could not be curtailed (priced as unserved energy)")

        # Concatenate arrays along time axis (last axis = hours); a failed
        # window's steps are NaN
        def _join(parts):
            return (np.concatenate(_with_failed_windows(parts, window_slots), axis=-1)
                    if parts else None)

        gen_output = _join(all_gen_output)
        gen_status = _join(all_gen_status)
        gen_startup = _join(all_gen_startup)
        curtailment_arr = _join(all_curtailment)
        bat_charge = _join(all_bat_charge)
        bat_discharge = _join(all_bat_discharge)
        bat_soc = _join(all_bat_soc)
        reserve_static = _join(all_reserve_static)
        reserve_dynamic = _join(all_reserve_dynamic)
        loss_reserve_static = _join(all_loss_reserve_static)
        loss_reserve_dynamic = _join(all_loss_reserve_dynamic)
        load_shed_arr = _join(all_load_shed)
        line_losses_arr = _join(all_line_losses)
        co2_emissions_arr = _join(all_co2_emissions)
        prices = _join(all_prices)
        voltage_angle = _join(all_voltage_angle)
        voltage_magnitude = _join(all_voltage_magnitude)
        reactive_generation = _join(all_reactive_generation)

        bat_spillage = _join(all_bat_spillage)
        ev_charging = _join(all_ev_charging)
        ev_v2g = _join(all_ev_v2g)
        ev_soc_arr = _join(all_ev_soc)
        ev_loss = _join(all_ev_loss)
        loss_of_inertia_arr = _join(all_loss_of_inertia)
        reservoir_level = _join(all_reservoir_level)
        reservoir_spillage = _join(all_reservoir_spillage)
        reservoir_pump = _join(all_reservoir_pump)
        electrolyzer_power = _join(all_electrolyzer_power)
        electrolyzer_h2 = _join(all_electrolyzer_h2)

        # Combine keyed series across windows (committed steps only)
        combined_power_flow = _concat_window_series(all_power_flow)
        ac_power_flow = ac_verification.join_windows(all_ac_power_flow)
        if ac_power_flow is not None:
            self._report_ac_verification(year, ac_power_flow)
        combined_n1_trans_duals = _concat_window_series(all_n1_trans_duals)
        n1_gen_duals_arr = _concat_window_series(all_n1_gen_duals).get("d")

        # Merge primary energy results across windows (committed steps only)
        pe_merged = (_merge_pe_windows(all_pe_results, self._pe_period_steps())
                     if any(pe is not None for pe, _, _ in all_pe_results) else None)

        # The year's RE share, energy-weighted: renewable over total
        # generation of the committed steps (not a mean of the windows')
        avg_re = re_share(total_re_generation, total_generation)

        # Aggregate bus-level results back to node-level whenever the bus
        # network is not the identity mapping over nodes (see
        # node_bus_mapping_required) — otherwise bus-indexed arrays are
        # exported as if node-indexed and every viewer misreads them.
        if self._bus_to_node is not None:
            # Quantity variables: SUM across buses in same node
            gen_output = self._aggregate_buses_to_nodes(gen_output, "sum")
            gen_startup = self._aggregate_buses_to_nodes(gen_startup, "sum")
            curtailment_arr = self._aggregate_buses_to_nodes(curtailment_arr, "sum")
            bat_charge = self._aggregate_buses_to_nodes(bat_charge, "sum")
            bat_discharge = self._aggregate_buses_to_nodes(bat_discharge, "sum")
            bat_soc = self._aggregate_buses_to_nodes(bat_soc, "sum")
            load_shed_arr = self._aggregate_buses_to_nodes(load_shed_arr, "sum")
            line_losses_arr = self._aggregate_buses_to_nodes(line_losses_arr, "sum")
            co2_emissions_arr = self._aggregate_buses_to_nodes(co2_emissions_arr, "sum")
            reserve_static = self._aggregate_buses_to_nodes(reserve_static, "sum")
            reserve_dynamic = self._aggregate_buses_to_nodes(reserve_dynamic, "sum")
            loss_reserve_static = self._aggregate_buses_to_nodes(loss_reserve_static, "sum")
            loss_reserve_dynamic = self._aggregate_buses_to_nodes(loss_reserve_dynamic, "sum")
            bat_spillage = self._aggregate_buses_to_nodes(bat_spillage, "sum")
            ev_charging = self._aggregate_buses_to_nodes(ev_charging, "sum")
            ev_v2g = self._aggregate_buses_to_nodes(ev_v2g, "sum")
            ev_soc_arr = self._aggregate_buses_to_nodes(ev_soc_arr, "sum")
            ev_loss = self._aggregate_buses_to_nodes(ev_loss, "sum")
            loss_of_inertia_arr = self._aggregate_buses_to_nodes(loss_of_inertia_arr, "sum")
            reservoir_level = self._aggregate_buses_to_nodes(reservoir_level, "sum")
            reservoir_spillage = self._aggregate_buses_to_nodes(reservoir_spillage, "sum")
            reservoir_pump = self._aggregate_buses_to_nodes(reservoir_pump, "sum")
            electrolyzer_power = self._aggregate_buses_to_nodes(electrolyzer_power, "sum")
            electrolyzer_h2 = self._aggregate_buses_to_nodes(electrolyzer_h2, "sum")
            # Units online: SUM across buses (a plant the master built is
            # spread over the node's buses, each piece with its own units)
            gen_status = self._aggregate_buses_to_nodes(gen_status, "sum")
            # Prices: MAX across buses (highest marginal price)
            prices = self._aggregate_buses_to_nodes(prices, "max")
            voltage_angle = self._aggregate_buses_to_nodes(voltage_angle, "max")

        # A failed window's steps are NaN at every node, a node without a bus
        # included (the bus-to-node sums leave it at zero)
        step_ok = np.concatenate([np.full(keep, ok) for keep, ok in window_slots])
        if failed_windows:
            def _blank(arr):
                if arr is None or arr.shape[-1] != step_ok.size:
                    return arr
                arr = arr.astype(float, copy=False)
                arr[..., ~step_ok] = np.nan
                return arr
            (gen_output, gen_status, gen_startup, curtailment_arr, bat_charge,
             bat_discharge, bat_soc, reserve_static, reserve_dynamic,
             loss_reserve_static, loss_reserve_dynamic, load_shed_arr, line_losses_arr,
             co2_emissions_arr, prices, voltage_angle, voltage_magnitude,
             reactive_generation, bat_spillage, ev_charging, ev_v2g, ev_soc_arr,
             ev_loss, loss_of_inertia_arr, reservoir_level, reservoir_spillage,
             reservoir_pump, electrolyzer_power, electrolyzer_h2) = (
                _blank(a) for a in (
                    gen_output, gen_status, gen_startup, curtailment_arr, bat_charge,
                    bat_discharge, bat_soc, reserve_static, reserve_dynamic,
                    loss_reserve_static, loss_reserve_dynamic, load_shed_arr,
                    line_losses_arr, co2_emissions_arr, prices, voltage_angle,
                    voltage_magnitude, reactive_generation, bat_spillage, ev_charging,
                    ev_v2g, ev_soc_arr, ev_loss, loss_of_inertia_arr, reservoir_level,
                    reservoir_spillage, reservoir_pump, electrolyzer_power,
                    electrolyzer_h2))

        # Demand of nodes without a load bus: in no power balance, so it is
        # reported as unserved load at its node (the adapter already added it
        # to load_shed_total, the cost breakdown and the objective).
        if all_unattached_shed and len(all_unattached_shed) == len(all_load_shed):
            unattached = _join(all_unattached_shed)
            if load_shed_arr is not None and load_shed_arr.shape == unattached.shape:
                load_shed_arr = load_shed_arr + unattached

        dispatched_steps = sum(keep for keep, ok in window_slots if ok)
        if failed_windows:
            logger.warning(
                f"Year {year}: {len(failed_windows)} of {num_windows} dispatch windows "
                f"failed to solve ({', '.join(map(str, failed_windows))}). Their "
                f"{hours - dispatched_steps} of {hours} steps are NaN in the hourly "
                "results, and the year's totals cover the other steps only.")

        logger.debug(f"Year {year} dispatch: obj=${total_objective:,.0f}, "
                      f"RE={avg_re:.1%}, CO2={total_emissions:.0f}t, time={total_solve_time:.1f}s")
        dispatch_line_losses = sum_line_losses(window_loss_totals)
        log_line_losses(f"Year {year} dispatch", dispatch_line_losses)

        year_result = YearResults(
            year=year,
            objective=total_objective,
            solve_time=total_solve_time,
            feasible=feasible,
            gen_output=gen_output,
            gen_status=gen_status,
            gen_startup=gen_startup,
            curtailment=curtailment_arr,
            bat_charge=bat_charge,
            bat_discharge=bat_discharge,
            bat_soc=bat_soc,
            reserve_static=reserve_static,
            reserve_dynamic=reserve_dynamic,
            loss_of_reserve_static=loss_reserve_static,
            loss_of_reserve_dynamic=loss_reserve_dynamic,
            load_shed_array=load_shed_arr,
            co2_emissions=co2_emissions_arr,
            power_flow=combined_power_flow if combined_power_flow else None,
            line_losses=line_losses_arr,
            voltage_angle=voltage_angle,
            voltage_magnitude=voltage_magnitude,
            reactive_generation=reactive_generation,
            ac_power_flow=ac_power_flow,
            prices=prices,
            demand=demand,
            bat_spillage=bat_spillage,
            ev_charging=ev_charging,
            ev_v2g=ev_v2g,
            ev_soc=ev_soc_arr,
            ev_loss=ev_loss,
            rooftop_generation=(
                self._rooftop_generation[year_idx * HOURS_STD_YEAR:
                                        (year_idx + 1) * HOURS_STD_YEAR]
                if self._rooftop_generation is not None else None
            ),
            loss_of_inertia=loss_of_inertia_arr,
            reservoir_level=reservoir_level,
            reservoir_spillage=reservoir_spillage,
            reservoir_pump=reservoir_pump,
            electrolyzer_power=electrolyzer_power,
            electrolyzer_h2=electrolyzer_h2,
            primary_energy=pe_merged,
            fuel_for_power=(pe_merged or {}).get("fuel_for_power") or None,
            load_shed=total_load_shed,
            re_penetration=avg_re,
            emissions=total_emissions,
            total_generation=total_generation,
            total_demand=total_demand_val,
            transmission_losses=total_losses,
            dispatch_line_losses=dispatch_line_losses,
            n1_gen_reserve_duals=n1_gen_duals_arr,
            n1_trans_reserve_duals=combined_n1_trans_duals if combined_n1_trans_duals else None,
            n1_binding_contingencies=all_n1_binding if all_n1_binding else None,
            n1_security_cost=total_n1_security_cost,
            cost_breakdown=accumulated_cost_breakdown if accumulated_cost_breakdown else None,
            operating_budget=op_budget,
            re_growth_cap={yc.cap.system: {"cap": yc.cap.share, "anchor": yc.cap.anchor,
                                           "share": yc.reached, "over": yc.over}
                           for yc in year_caps} or None,
            failed_windows=failed_windows,
            dispatched_steps=dispatched_steps,
            year_steps=hours,
            dispatched_mask=step_ok if failed_windows else None,
        )

        # Compute derived metrics (LCOE, capacity factors, etc.)
        self._compute_derived_metrics(year_result)

        return year_result

    # Hourly inputs and outputs of the derived metrics (last axis = steps),
    # and their outputs of the whole year
    _DERIVED_INPUTS = ("gen_output", "gen_startup", "prices", "bat_charge", "bat_discharge",
                       "reservoir_pump")
    _DERIVED_OUTPUTS = ("capacity_factor", "operating_cost", "bat_capacity_factor",
                        "price_energy_component", "price_congestion_component")
    _DERIVED_YEAR_OUTPUTS = ("lcoe", "bat_lcoe", "technology_selling_prices")

    def _compute_derived_metrics(self, result: YearResults):
        """Compute derived metrics from raw optimization results (in-place).

        Computes: capacity factors, the hourly operating cost, the year's
        LCOE, technology selling prices, and price decomposition. With
        dispatch windows that failed, over the steps that were dispatched:
        the others are NaN in the hourly metrics.
        """
        mask = result.dispatched_mask
        steps = 0 if mask is None else mask.size
        if mask is None or result.gen_output is None \
                or result.gen_output.shape[-1] != steps:
            self._derived_metrics_of(result)
            return
        cols = np.flatnonzero(mask)
        part = replace(result, **{
            name: getattr(result, name)[..., cols] for name in self._DERIVED_INPUTS
            if getattr(result, name) is not None})
        self._derived_metrics_of(part)
        for name in self._DERIVED_OUTPUTS:
            arr = getattr(part, name)
            if arr is None:
                continue
            full = np.full(arr.shape[:-1] + (steps,), np.nan)
            full[..., cols] = arr
            setattr(result, name, full)
        for name in self._DERIVED_YEAR_OUTPUTS:
            setattr(result, name, getattr(part, name))
        # Selling prices keep the step of each row in the year
        for tech in (part.technology_selling_prices or {}).values():
            rows = tech.get("prices_weights")
            if rows is not None and len(rows):
                rows[:, 2] = cols[rows[:, 2].astype(int)]

    def _existing_cost_views(self, units: dict, in_service: Optional[list],
                             power_key: str) -> list[SimpleNamespace]:
        """What :meth:`_derived_metrics_of` reads of the units of the config,
        per node: ``power`` (MW in service, see :meth:`_rebuild_unit_names`),
        ``fixed_om`` ($ per year of it) and the unit's own costs. What is
        already there carries no investment (``annuity`` 0)."""
        views = []
        for i, (key, unit) in enumerate(units.items()):
            power = list((in_service[i] if in_service and i < len(in_service) else None)
                         or getattr(unit, power_key))
            fixed = _per_node_list(getattr(unit, "fixed_cost", None) or [], len(power))
            views.append(SimpleNamespace(
                unit=unit, name=getattr(unit, "name", key), type=getattr(unit, "type", ""),
                power=power, fixed_om=[c * mw for c, mw in zip(fixed, power)],
                annuity=[0.0] * len(power), fuel_cost=getattr(unit, "fuel_cost", None) or [],
                maintenance_cost=unit.maintenance_cost,
                start_up_cost=getattr(unit, "start_up_cost", None) or []))
        return views

    def _built_cost_view(self, key: str, vdata: dict, power: list, charged_power: list,
                         annuity) -> SimpleNamespace:
        """:meth:`_existing_cost_views` of a unit the master built, whose
        lists are per bus: MW and $ summed per node, costs per MWh taken at
        the node's first bus (every bus of a node has the node's cost).
        *charged_power* is the MW its ``fixed_cost`` applies to, *annuity*
        the investment it pays per year at each node
        (:meth:`_investment_annuities`)."""
        num_nodes = self._num_nodes

        def costs(field):
            values = vdata.get(field) or []
            buses = self._buses_of_unit(vdata, len(values))
            if buses is None:
                return _pad_zeros(values, num_nodes)[:num_nodes]
            out = {}
            for bus, value in zip(buses, values):
                out.setdefault(bus.parent_node, value)
            return [out.get(n, 0.0) for n in range(num_nodes)]

        fixed = _per_node_list(vdata.get("fixed_cost") or [], len(charged_power))
        return SimpleNamespace(
            unit=SimpleNamespace(fuel=vdata.get("fuel", "None")),
            name=vdata.get("name", key), type=vdata.get("type", "Renewable"),
            power=self._unit_power_by_node(vdata, power),
            fixed_om=self._unit_power_by_node(
                vdata, [c * mw for c, mw in zip(fixed, charged_power)]),
            annuity=[0.0] * num_nodes if annuity is None else list(annuity),
            fuel_cost=costs("fuel_cost"), maintenance_cost=costs("maintenance_cost"),
            start_up_cost=costs("start_up_cost"))

    def _investment_annuities(self, investments: dict[int, dict], year: int
                              ) -> dict[str, np.ndarray]:
        """What the capacity the master built pays in *year* for its
        investment, ``{unit key of the dispatch: $ per year per node}``: each
        build of *investments* (``{year of entry: {key: MW or MWh}}``) still
        within its technology's lifetime × its cost at the node × the annuity
        the master charges it (:func:`annuity_factor`)."""
        sys = self.primary_system
        techs, bats = list(sys.technologies.items()), list(sys.battery_technologies.items())
        rate = float(getattr(sys, "discount_rate", 0.05))
        out: dict[str, np.ndarray] = {}
        for entry, values in investments.items():
            builds = attr_builds({f"investment_{key}": mw for key, mw in
                                  self._node_investments(values).items()})
            for kind, candidates, cost_key in (
                    ("tech", techs, "invest_cost"), ("bat_power", bats, "invest_cost_power"),
                    ("bat_energy", bats, "invest_cost_energy")):
                for t, per_node in builds[kind].items():
                    if t >= len(candidates):
                        continue
                    key, tech = candidates[t]
                    if not within_life(int(entry), tech.lifetime, year):
                        continue
                    factor = annuity_factor(rate, tech.lifetime, tech.lead_time)
                    cost = _per_node_list(getattr(tech, cost_key), self._num_nodes)
                    annuity = out.setdefault(f"inv_{key}", np.zeros(self._num_nodes))
                    for n, mw in per_node.items():
                        if 0 <= n < self._num_nodes:
                            annuity[n] += mw * float(cost[n]) * factor
        return out

    def _derived_metrics_of(self, result: YearResults):
        """The derived metrics of ``_compute_derived_metrics`` over every
        step of *result*'s arrays."""
        sys = self.primary_system

        # Build full generator/battery lists including virtual units from
        # investment technologies (matching Julia solver ordering).
        # Uses _current_units_config which is set per-year before dispatch.
        units_cfg = getattr(self, '_current_units_config', {})
        annuities = getattr(self, '_unit_annuities', None) or {}
        generators = self._existing_cost_views(
            sys.generators, getattr(self, "_gen_in_service_mw", None), "rated_power")
        batteries = self._existing_cost_views(
            sys.batteries, getattr(self, "_bat_in_service_mw", None), "MaxDischargePower")

        # Append virtual generators (same filter as adapter and _rebuild_unit_names)
        for key, vdata in units_cfg.items():
            if key in sys.generators:
                continue
            if vdata.get("_type") == "battery" or vdata.get("type") == "Storage":
                continue
            if "rated_power" not in vdata:
                continue
            rp = vdata["rated_power"]
            if not rp or max(rp) < 0.01:
                continue
            generators.append(self._built_cost_view(
                key, vdata, rp, rp, annuities.get(key)))

        # Append virtual batteries (same filter as adapter and _rebuild_unit_names)
        for key, vdata in units_cfg.items():
            if key in sys.batteries:
                continue
            if vdata.get("_type") != "battery" and vdata.get("type") != "Storage":
                continue
            cap = vdata.get("capacity", [])
            charge_pow = vdata.get("MaxChargePower", [])
            if not cap or (max(cap) < 0.01 and max(charge_pow) < 0.01):
                continue
            # The dispatch charges the fixed O&M of its degraded power with
            # a cost scaled to the rated one (_build_config_from_cumulative)
            power = vdata.get("MaxDischargePower", charge_pow)
            batteries.append(self._built_cost_view(
                key, vdata, vdata.get("_rated_discharge_power") or power, power,
                annuities.get(key)))

        # --- Capacity factors: output over the MW in service at the node ---
        def _capacity_factor(output, units):
            cf = np.zeros_like(output)
            for u, unit in enumerate(units[:output.shape[0]]):
                for n, mw in enumerate(unit.power[:output.shape[1]]):
                    if mw > 0:
                        cf[u, n, :] = output[u, n, :] / mw
            return cf

        if result.gen_output is not None:
            result.capacity_factor = _capacity_factor(result.gen_output, generators)
        if result.bat_discharge is not None:
            result.bat_capacity_factor = _capacity_factor(result.bat_discharge, batteries)

        # --- Operating cost and LCOE (generators) ---
        # Fallback fuel cost: when gen.fuel_cost[n] is 0 (Grid Builder produced
        # configs where per-generator cost arrays are zero and operational cost
        # flows via `fuels:` + technology efficiency instead), compute the
        # per-MWh-electricity cost as price/energy_content/efficiency. Without
        # this fallback the cost comes out 0 for every generator that uses
        # the fuel-registry cost model, even when the generator dispatches.
        gui_techs = getattr(sys, 'gui_technologies', None) or {}
        fuels_at = getattr(sys, 'fuels_at', lambda n: getattr(sys, 'fuels', None) or {})

        def _fuel_based_cost(gen, n) -> float:
            fuel_name = getattr(gen, 'fuel', None)
            if not isinstance(fuel_name, str) or not fuel_name:
                return 0.0
            fuel = fuels_at(n).get(fuel_name)
            if fuel is None:
                return 0.0
            price = getattr(fuel, 'price_base', None)
            if price is None or price <= 0:
                price = getattr(fuel, 'price', 0.0) or 0.0
            energy = getattr(fuel, 'energy_content', None) or 1.0
            if price <= 0 or energy <= 0:
                return 0.0
            eff = 0.0
            tech_id = getattr(gen, 'technology', None)
            if tech_id and isinstance(gui_techs, dict):
                tech = gui_techs.get(tech_id)
                if isinstance(tech, dict):
                    eff = float(tech.get('eff_at_rated', 0.0) or 0.0)
            if eff <= 0:
                eff_list = getattr(gen, 'eff_at_rated', None)
                if eff_list and n < len(eff_list) and eff_list[n] > 0:
                    eff = float(eff_list[n])
            if eff <= 0:
                return 0.0
            return float(price) / float(energy) / eff

        def _bought(energy, u, n) -> float:
            """$ paid for *energy* [unit x node x step] at the node's prices;
            NaN when it took some and the run has no prices."""
            if energy is None or u >= energy.shape[0] or not energy[u, n].any():
                return 0.0
            if result.prices is None or n >= result.prices.shape[0]:
                return np.nan
            return float((energy[u, n] * result.prices[n]).sum())

        if result.gen_output is not None:
            n_gen, n_nodes, hours = result.gen_output.shape
            operating = np.zeros_like(result.gen_output)
            lcoe = np.full((n_gen, n_nodes), np.nan)
            for g, gen in enumerate(generators[:n_gen]):
                for n in range(min(n_nodes, len(gen.fuel_cost))):
                    output = result.gen_output[g, n, :]
                    mask = output > 1e-6
                    if not np.any(mask):
                        continue
                    fc = gen.fuel_cost[n]
                    if fc <= 0:
                        fc = _fuel_based_cost(gen.unit, n)
                    # The fuel price of this year, as the dispatch charged it
                    fc *= fuel_price_factor(fuels_at(n), getattr(gen.unit, 'fuel', None),
                                            result.year,
                                            self._fuel_price_base_year(result.year))
                    # Fixed O&M ($/yr) of the MW in service over these hours,
                    # spread over the energy produced in them
                    fxc = gen.fixed_om[n] * hours / HOURS_STD_YEAR / float(output.sum())
                    total_cost = (fc + fxc + gen.maintenance_cost[n]) * output
                    # Add startup cost if available
                    # (one of num_units units costs start_up_cost / num_units)
                    if result.gen_startup is not None and g < result.gen_startup.shape[0]:
                        su = gen.start_up_cost[n] if n < len(gen.start_up_cost) else 0.0
                        units = (self._gen_num_units[g] if g < len(self._gen_num_units)
                                 else [])
                        su /= max(1, units[n] if n < len(units) else 1)
                        total_cost += su * result.gen_startup[g, n, :]
                    operating[g, n, mask] = total_cost[mask] / output[mask]
                    lcoe[g, n] = (float(total_cost.sum()) + _bought(result.reservoir_pump, g, n)
                                  + gen.annuity[n] * hours / HOURS_STD_YEAR) / output.sum()
            result.operating_cost = operating
            result.lcoe = lcoe

        # --- LCOE (batteries): what it buys, O&M and investment, over the
        # energy it delivers ---
        if result.bat_charge is not None and result.bat_discharge is not None:
            n_bat, n_nodes, hours = result.bat_discharge.shape
            bat_lcoe = np.full((n_bat, n_nodes), np.nan)
            for b, bat in enumerate(batteries[:n_bat]):
                for n in range(min(n_nodes, len(bat.power))):
                    charge = result.bat_charge[b, n, :]
                    discharge = result.bat_discharge[b, n, :]
                    if not np.any(discharge > 1e-6):
                        continue
                    mc = bat.maintenance_cost[n] if n < len(bat.maintenance_cost) else 0.0
                    bat_lcoe[b, n] = (
                        _bought(result.bat_charge, b, n)
                        + mc * float((charge + discharge).sum())
                        + (bat.fixed_om[n] + bat.annuity[n]) * hours / HOURS_STD_YEAR
                    ) / discharge.sum()
            result.bat_lcoe = bat_lcoe

        # --- Price decomposition (energy lambda + congestion mu) ---
        if result.prices is not None and result.prices.ndim == 2:
            # Energy component = system average price per timestep
            energy_lambda = result.prices.mean(axis=0)  # [hour]
            # Congestion component = nodal deviation from system average
            congestion_mu = result.prices - energy_lambda[np.newaxis, :]  # [node x hour]
            result.price_energy_component = energy_lambda
            result.price_congestion_component = congestion_mu

        # --- Technology selling prices ---
        if result.gen_output is not None and result.prices is not None:
            tech_prices = {}
            n_gen = result.gen_output.shape[0]
            hours = result.gen_output.shape[2]
            # Keyed by the unit's HDF5 dataset name: unique (homonymous
            # generators no longer overwrite each other) and '/'-free.
            known = list(getattr(self, "_gen_names", None) or [])
            names = known if len(known) == len(generators) else [g.name for g in generators]
            ds_names = self._h5_unit_names(names)

            for g, gen in enumerate(generators):
                if g >= n_gen:
                    break
                name = ds_names[g]
                rows = []
                total_gen = 0.0
                total_rev = 0.0
                for n in range(min(result.gen_output.shape[1], len(gen.power))):
                    prices_n = result.prices[n, :] if n < result.prices.shape[0] else np.zeros(hours)
                    for t in range(hours):
                        output = result.gen_output[g, n, t]
                        if output > 1e-6 and np.isfinite(prices_n[t]):
                            rows.append([prices_n[t], output, t])
                            total_gen += output
                            total_rev += prices_n[t] * output

                if rows:
                    tech_prices[name] = {
                        "prices_weights": np.array(rows),
                        "total_generation": total_gen,
                        "total_revenue": total_rev,
                        "average_selling_price": total_rev / total_gen if total_gen > 0 else 0.0,
                        "technology_type": gen.type,
                    }

            result.technology_selling_prices = tech_prices

        logger.debug("Computed derived metrics (CF, operating cost, LCOE, selling prices, "
                     "price decomposition)")

    def _build_pe_sources_from_entries(
        self, system_config, num_nodes: int,
    ) -> dict:
        """Build PE-adapter ``fuels_config`` from fuel_entry_points + storage.

        When the YAML config defines ``fuel_entry_points`` but not
        ``primary_energy_sources``, we synthesise the per-fuel, per-node
        arrays that the ``PrimaryEnergyAdapter`` expects.
        """
        # Collect all fuels served by entry points
        fuel_names: set[str] = set()
        for fe in system_config.fuel_entry_points:
            fuels = fe.fuels if fe.fuels else ([fe.fuel] if fe.fuel else [])
            fuel_names.update(fuels)
        if not fuel_names:
            return {}

        # Aggregate per-fuel, per-node: max_availability, import_cost
        avail = {f: [0.0] * num_nodes for f in fuel_names}
        cost = {f: [0.0] * num_nodes for f in fuel_names}
        # Per-fuel supply-stress params (transit lead time, disruption window).
        # The solver source is per-fuel (one scalar each), so reconcile across
        # the entry points feeding a fuel: take the longest transit and the
        # most severe disruption (lowest availability) window.
        transit = {f: 0.0 for f in fuel_names}
        disrupt = {f: {"start": 0, "end": 0, "avail": 1.0} for f in fuel_names}

        def _fp_attr(fp, key, default):
            return (fp.get(key, default) if isinstance(fp, dict)
                    else getattr(fp, key, default))

        for fe in system_config.fuel_entry_points:
            node = fe.node if fe.node < num_nodes else 0
            fuels = fe.fuels if fe.fuels else ([fe.fuel] if fe.fuel else [])
            for fuel in fuels:
                if fuel not in fuel_names:
                    continue
                fp = fe.fuel_params.get(fuel, {})
                rate = _fp_attr(fp, 'max_import_rate', fe.max_import_rate)
                ic = _fp_attr(fp, 'import_cost', fe.import_cost)
                # max_import_rate is in units/hour, convert to units/year for max_availability
                avail[fuel][node] += float(rate) * 8760.0
                # Take the cheapest cost when multiple entries feed the same node
                if cost[fuel][node] == 0.0:
                    cost[fuel][node] = float(ic)
                else:
                    cost[fuel][node] = min(cost[fuel][node], float(ic))
                # Supply stress: longest transit, most severe disruption window
                transit[fuel] = max(
                    transit[fuel],
                    float(_fp_attr(fp, 'transport_transit_days_per_100km', 0.0)))
                d_start = int(_fp_attr(fp, 'disruption_start_hour', 0))
                d_end = int(_fp_attr(fp, 'disruption_end_hour', 0))
                d_avail = float(_fp_attr(fp, 'disruption_availability', 1.0))
                if d_end > d_start and d_avail < disrupt[fuel]["avail"]:
                    disrupt[fuel] = {"start": d_start, "end": d_end, "avail": d_avail}

        # Aggregate per-fuel, per-node storage from fuel_infrastructure.storage_facilities
        stor_cap = {f: [0.0] * num_nodes for f in fuel_names}
        stor_init = {f: [0.5] * num_nodes for f in fuel_names}
        min_stor = {f: 0.1 for f in fuel_names}

        infra = getattr(system_config, 'fuel_infrastructure', None)
        if infra:
            facilities = {}
            if hasattr(infra, 'storage_facilities'):
                facilities = infra.storage_facilities if isinstance(infra.storage_facilities, dict) else {}
            elif isinstance(infra, dict):
                facilities = infra.get('storage_facilities', {})

            for _fac_key, fac in facilities.items():
                fac_d = fac if isinstance(fac, dict) else (fac.model_dump() if hasattr(fac, 'model_dump') else fac.__dict__)
                fac_node = int(fac_d.get('node', 0))
                if fac_node >= num_nodes:
                    fac_node = 0
                fac_fuels = fac_d.get('fuels', [])
                if not fac_fuels:
                    f = fac_d.get('fuel', '')
                    if f:
                        fac_fuels = [f]
                fp_dict = fac_d.get('fuel_params', {})
                for fuel in fac_fuels:
                    if fuel not in fuel_names:
                        continue
                    fp = fp_dict.get(fuel, {})
                    if isinstance(fp, dict):
                        cap = fp.get('capacity', fac_d.get('capacity', 0.0))
                        init = fp.get('initial_level', fac_d.get('initial_level', 0.5))
                        ml = fp.get('min_level', fac_d.get('min_level', 0.1))
                    else:
                        cap = getattr(fp, 'capacity', fac_d.get('capacity', 0.0))
                        init = getattr(fp, 'initial_level', fac_d.get('initial_level', 0.5))
                        ml = getattr(fp, 'min_level', fac_d.get('min_level', 0.1))
                    stor_cap[fuel][fac_node] += float(cap)
                    stor_init[fuel][fac_node] = float(init)
                    min_stor[fuel] = min(min_stor[fuel], float(ml))

        pe_sources = {}
        for fuel in sorted(fuel_names):
            pe_sources[fuel] = {
                'name': fuel,
                'unit': 'ton',
                'max_availability': avail[fuel],
                'import_cost': cost[fuel],
                'storage_capacity': stor_cap[fuel],
                'initial_storage_level': stor_init[fuel],
                'min_storage_level': min_stor[fuel],
                'transport_transit_days_per_100km': transit[fuel],
                'disruption_start_hour': disrupt[fuel]["start"],
                'disruption_end_hour': disrupt[fuel]["end"],
                'disruption_availability': disrupt[fuel]["avail"],
            }
            # Get unit from fuels definition
            fuel_def = system_config.fuels.get(fuel)
            if fuel_def:
                pe_sources[fuel]['unit'] = getattr(fuel_def, 'unit', 'ton')

        logger.debug(f"Auto-built PE sources from fuel_entry_points: "
                     f"{list(pe_sources.keys())}")
        for fk, fv in pe_sources.items():
            logger.debug(f"  PE source {fk}: max_avail={fv['max_availability']}, "
                        f"import_cost={fv['import_cost']}, "
                        f"storage_cap={fv['storage_capacity']}")
        return pe_sources

    def _pe_period_steps(self) -> int:
        """Primary-energy period length in timesteps (``primary_energy_resolution`` hours)."""
        res_h = getattr(self.config.temporal, 'resolution_hours', 1) or 1
        return max(1, int(self.config.temporal.primary_energy_resolution) // res_h)

    def _solve_window(
        self,
        year: int,
        window: int,
        demand: np.ndarray,
        hours: int,
        num_nodes: int,
        boundary_conditions: dict,
        units_config: Optional[dict] = None,
        sectoral_demand: Optional[Dict[str, np.ndarray]] = None,
        ev_config_data: Optional[Dict] = None,
        start_hour: int = 0,
        rooftop_generation: Optional[np.ndarray] = None,
        re_penetration_target: Optional[float] = None,
        keep_hours: Optional[int] = None,
        operating_budget: Optional[float] = None,
        mid_term_step_hours: Optional[int] = None,
        operating_budget_price: Optional[float] = None,
        re_cap: Optional[list[tuple]] = None,
        re_target_ranges: Optional[list[tuple[int, int]]] = None,
    ) -> Optional[dict]:
        """
        Solve a single rolling horizon window.

        Args:
            year: Current simulation year
            window: Window index
            demand: Window demand array (hours x nodes)
            hours: Number of hours in this window
            start_hour: Start hour within the year (for availability profile slicing)
            num_nodes: Number of nodes
            boundary_conditions: Battery SOC, generator status from previous window
            keep_hours: Steps of this window that are committed (the next
                window starts after them); the boundary state handed to the
                next window is taken there. Defaults to the whole window.
            operating_budget: The operating budget ($) of the window's
                committed steps (what the year's ``YearStock`` gives them, or
                ``window_operating_budget``), or the year's for the mid-term
                run; None: no budget.
            operating_budget_price: Price of a $ above it; None: the
                dispatch's own (``max_annual_operating_cost``).
            re_cap: Per system, its nodes (0-based), the renewable energy
                (MWh) the committed steps may use of the year's growth cap
                and what all the window's steps, look-ahead included, may
                (``YearRECap.window``; None: no limit on them); None: no cap.
            re_target_ranges: First and last step (0-based) of each stretch
                the RE target is held over (the year's mid-term run: the
                steps of each window); None: the whole window.
            units_config: Current units configuration (with investments applied)
            sectoral_demand: Sectoral demand arrays for this window
            ev_config_data: EV configuration data for this window
            rooftop_generation: Rooftop solar generation array (hours x nodes) or None
            mid_term_step_hours: Set for the year's mid-term scheduling run
                (``_mid_term_schedule``): the model is built on
                steps of this many hours as an economic dispatch, without
                N-1 security or the fuel supply chain (and the caller hands
                it no operating budget).

        Returns:
            Dictionary with window results or None if infeasible
        """
        solve_start = time.time()
        mid_term = mid_term_step_hours is not None
        label = "Mid-term schedule" if mid_term else f"Window {window + 1}"

        try:
            # Use updated units_config or fall back to primary system
            system_config = self.primary_system

            # In development mode, PowerSystem runs as economic_dispatch subproblem
            # (investments are fixed by MasterProblem, only operations are optimized)
            # Optionally use unit_commitment for more realistic operational costs
            if self.config.simulation_mode == "development":
                master_cfg = getattr(self.config, 'master_problem', None)
                if master_cfg and getattr(master_cfg, 'use_uc_in_dispatch', False):
                    ps_mode = "unit_commitment"
                else:
                    ps_mode = "economic_dispatch"
            else:
                ps_mode = self.config.simulation_mode

            # The mid-term schedule: a linear program on its own time step,
            # with the linear (DC) flow whatever the windows' formulation is,
            # as Dispa-SET's (trade limits) and PyPSA's (linearised flow)
            run_config = self.config
            run_mode = self.config.simulation_mode
            # With the electrolyzers the master built up to this year
            run_system = self._dispatch_system(year)
            if mid_term:
                ps_mode = "economic_dispatch"
                # No simulation mode of n1_security.apply_to_modes
                run_mode = "mid_term_scheduling"
                run_config = self.config.model_copy(update={
                    "temporal": self.config.temporal.model_copy(update={
                        "resolution_hours": int(mid_term_step_hours),
                        "use_rolling_horizon": False,
                    }),
                    "solver": linear_solver(self.config.solver)})
                run_system = run_system.model_copy(update={"power_flow_mode": "dcopf"})

            # What a window's input holds that no window changes (the units'
            # vectors, the network) is converted once and kept for the run
            static_conversions = getattr(self, "_static_conversions", None)
            if static_conversions is None:
                static_conversions = self._static_conversions = StaticConversions()

            # Create PowerSystem adapter with cached availability and inflow
            # Pass ESFEXConfig (not just SystemConfig) so the adapter can
            # access temporal.resolution_hours for correct availability slicing
            ps = PowerSystemAdapter(
                config=run_config,
                demand=demand,
                hours=hours,
                num_nodes=num_nodes,
                year=year,
                base_year=self.state.base_year,
                mode=ps_mode,
                # N-1 apply_to_modes lists simulation modes, not ps_mode
                run_mode=run_mode,
                availability_cache=self._availability_cache,
                inflow_cache=getattr(self, "_inflow_cache", None),
                start_hour=start_hour,
                # Names the window in the solver warnings
                window=window,
                boundary_conditions=boundary_conditions,
                units_config=units_config,
                sectoral_demand=sectoral_demand or {},
                ev_config_data=ev_config_data,
                rooftop_generation=rooftop_generation,
                re_penetration_target=re_penetration_target,
                re_target_ranges=re_target_ranges if mid_term else None,
                system_config=run_system,
                config_path=self.config_path,
                static_conversions=static_conversions,
            )

            # Build power system model
            ps.build_model()

            # Integrate primary energy (fuel supply chain) if enabled and configured
            pe = None
            if self._pe_enabled(system_config) and not mid_term:
                try:
                    # Build generator list as dicts for PE adapter.
                    # MUST match the PowerSystemAdapter ordering: original gens
                    # first, then virtual investment gens from units_config.
                    gen_list = []
                    for gk, gc in system_config.generators.items():
                        gen_dict = gc.model_dump() if hasattr(gc, 'model_dump') else gc.__dict__.copy()
                        gen_dict['name'] = gk
                        gen_list.append(gen_dict)
                    # Append virtual generators (investments) so indices match
                    if units_config:
                        for vk, vdata in units_config.items():
                            if vk in system_config.generators:
                                continue  # already included above
                            if vdata.get("_type") == "battery" or vdata.get("type") == "Storage":
                                continue
                            if "rated_power" not in vdata:
                                continue
                            rp = vdata["rated_power"]
                            if not rp or max(rp) < 0.01:
                                continue
                            gen_dict = dict(vdata)
                            gen_dict['name'] = vdata.get('name', vk)
                            gen_list.append(gen_dict)

                    res_h = getattr(self.config.temporal, 'resolution_hours', 1)
                    pe_init_storage = boundary_conditions.get('pe_storage_levels')
                    if pe_init_storage and window <= 3:
                        logger.debug(f"Window {window + 1}: PE initial_storage_levels = {pe_init_storage}")

                    pe = PrimaryEnergyAdapter(
                        year=year,
                        base_year=self.state.base_year,
                        hours=hours,
                        num_nodes=num_nodes,
                        generators=gen_list,
                        primary_energy_resolution=self._pe_period_steps(),
                        # The run's mode: a development run ends each window
                        # with its tanks at least 10 % full
                        mode=self.config.simulation_mode,
                        # Fuel storage and routes the master built up to this
                        # year (the dispatch builds none)
                        cumulative_capacities=self._dispatch_pe_capacities(year),
                        initial_storage_levels=pe_init_storage,
                        step_hours=res_h,
                        year_hour_offset=start_hour,
                        # Fuel the previous window shipped that is still in transit
                        scheduled_arrivals=boundary_conditions.get('pe_in_transit'),
                        # Quota of the supply period in progress that the
                        # previous window left
                        period_quota_carry=boundary_conditions.get('pe_period_quota'),
                        keep_steps=min(keep_hours, hours) if keep_hours else hours,
                        **self._pe_inputs(system_config, num_nodes),
                    )

                    # Create PE variables in the same JuMP model, each fuel
                    # only at the nodes it reaches
                    pe.create_variables(ps._jl_model, power_system=ps)

                    # Couple PE to PowerSystem (adds coupling constraints + PE objective)
                    pe.integrate_with_power_system(ps)

                    logger.debug(f"Window {window + 1}: Primary energy integrated")
                except Exception as e:
                    logger.warning(f"Window {window + 1}: Primary energy integration failed: {e}")
                    pe = None

            # The window's share of the year's operating budget, over its
            # committed steps (the objective is complete now, PE included)
            if operating_budget is not None:
                ps.add_operating_budget(
                    operating_budget, keep_steps=min(keep_hours, hours) if keep_hours else hours,
                    primary_energy=pe, penalty=operating_budget_price)
            # What the window may use of the year's RE growth cap
            if re_cap:
                ps.add_re_growth_cap(
                    re_cap, keep_steps=min(keep_hours, hours) if keep_hours else hours)

            # Solve the (possibly coupled) model
            status = ps.solve()

            if status != 1:  # Not optimal
                status_desc = {-1: "INFEASIBLE", -2: "UNBOUNDED", 0: "NOT_SOLVED"}.get(status, f"status={status}")
                logger.warning(f"{label} not optimal ({status_desc})")
                # Export LP file for debugging
                lp_dir = self.output_dir / "logs"
                lp_dir.mkdir(parents=True, exist_ok=True)
                lp_file = lp_dir / (f"mid_term_infeasible_y{year}.lp" if mid_term else
                                    f"window_infeasible_y{year}_w{window + 1}.lp")
                try:
                    written = ps.write_lp(str(lp_file))
                    logger.debug(f"Non-optimal window model exported to: {written}")
                except Exception as e:
                    logger.warning(f"Could not export LP: {e}")
                return None

            # Steps committed from this window (the next window solves the
            # overlap tail again): the scalar totals and costs cover only
            # these, and the boundary state is taken where they end.
            k = min(keep_hours, hours) if keep_hours else hours

            # Extract results
            solution = ps.get_solution_values(keep_steps=k, primary_energy=pe)

            # Extract primary energy results and storage carry-over
            pe_results = None
            if pe is not None:
                try:
                    pe_results = pe.get_results(keep_steps=k)
                except Exception as e:
                    logger.warning(f"Window {window + 1}: PE result extraction failed: {e}")
                if pe_results:
                    # Fuel burnt per coupled unit, keyed by the unit's name
                    unit_names = unique_unit_names([g["name"] for g in gen_list])
                    pe_results["fuel_for_power"] = {
                        unit_names[g]: arr
                        for g, arr in (pe_results.get("fuel_for_power") or {}).items()
                        if 0 <= g < len(unit_names)
                    }

            # Extract boundary conditions for next window, at the end of the
            # committed part: the next window starts there, not at the end of
            # this window's look-ahead (overlap) tail.
            new_boundary = {}

            def _state_at(arr):
                # Level arrays have hours+1 columns (column t = level at the
                # start of step t); flow arrays have one column per step.
                if arr is None or not hasattr(arr, 'ndim') or arr.ndim < 2:
                    return None
                return arr[..., k] if arr.shape[-1] > hours else arr[..., k - 1]

            bat_soc = _state_at(solution.get('bat_soc'))
            if bat_soc is not None:
                new_boundary['battery_soc'] = bat_soc

            # Unit commitment: the units online in the last steps, for the
            # start-ups and what is left of min_up / min_down
            gen_status = solution.get('gen_status')
            if gen_status is not None and hasattr(gen_status, 'ndim') and gen_status.ndim == 3:
                new_boundary['gen_status_before'] = _status_before_next_window(
                    boundary_conditions.get('gen_status_before'), gen_status[..., :k],
                    _commitment_steps(units_config or system_config.generators,
                                      self.config.temporal.resolution_hours))

            # Ramp continuity: gen_output of the last committed step.
            gen_output = solution.get('gen_output')
            if gen_output is not None and hasattr(gen_output, 'ndim') and gen_output.ndim == 3:
                new_boundary['gen_output_prev'] = _state_at(gen_output)

            # Battery ramp continuity: charge and discharge of the last
            # committed step (battery × bus)
            for _src, _dst in (('bat_discharge', 'battery_discharge_prev'),
                               ('bat_charge', 'battery_charge_prev')):
                _arr = solution.get(_src)
                if _arr is not None and hasattr(_arr, 'ndim') and _arr.ndim == 3:
                    new_boundary[_dst] = _state_at(_arr)

            # Reservoir continuity: water level (overrides the configured
            # initial fraction on the next window).
            reservoir_level = solution.get('reservoir_level')
            if reservoir_level is not None and hasattr(reservoir_level, 'ndim') and reservoir_level.ndim == 3:
                new_boundary['reservoir_level'] = _state_at(reservoir_level)

            # Carry PE tank levels and fuel still in transit to the next window
            if pe is not None:
                try:
                    new_boundary['pe_storage_levels'] = pe.get_final_storage_levels(step=k)
                    new_boundary['pe_in_transit'] = pe.get_in_transit_arrivals(step=k)
                    # ... and what is left of the supply period the next
                    # window starts inside
                    new_boundary['pe_period_quota'] = pe.get_period_quota_carry(step=k)
                except Exception as e:
                    logger.warning(f"Window {window + 1}: Could not extract PE storage levels: {e}")
                    import traceback
                    logger.warning(traceback.format_exc())

            result = {
                "window": window,
                "objective": solution.get('objective', 0.0),
                "solve_time": time.time() - solve_start,
                # Line losses against those of the flows (whole window,
                # look-ahead included), or None
                "loss_totals": getattr(ps, "loss_totals", None),
                "status": solution.get('status', 'Unknown'),
                "boundary_conditions": new_boundary,
                # Generation arrays [gen x node x hour]
                "gen_output": solution.get('gen_output'),
                "gen_status": solution.get('gen_status'),
                "gen_startup": solution.get('gen_startup'),
                "curtailment": solution.get('curtailment'),
                # Storage arrays [bat x node x hour]
                "bat_charge": solution.get('bat_charge'),
                "bat_discharge": solution.get('bat_discharge'),
                "bat_soc": solution.get('bat_soc'),
                # Reserve arrays [node x hour]
                "reserve_static": solution.get('reserve_static'),
                "reserve_dynamic": solution.get('reserve_dynamic'),
                "loss_of_reserve_static": solution.get('loss_of_reserve_static'),
                "loss_of_reserve_dynamic": solution.get('loss_of_reserve_dynamic'),
                # Load shedding [node x hour] and CO2 [node x hour]
                "load_shed": solution.get('load_shed'),
                # Demand of nodes without a load bus, unserved [node x hour]
                "unattached_load_shed": solution.get('unattached_load_shed'),
                "co2_emissions": solution.get('co2_emissions'),
                # Network
                "energy_prices": solution.get('energy_prices'),
                "power_flow": solution.get('power_flow'),
                "power_flow_by_line": solution.get('power_flow_by_line'),
                "line_losses": solution.get('line_losses'),
                "voltage_angle": solution.get('voltage_angle'),
                "voltage_magnitude": solution.get('voltage_magnitude'),
                "reactive_generation": solution.get('reactive_generation'),
                # EV / V2G dispatch [node x hour] — produced by Julia when
                # ev_config is set; must be propagated here or the year-level
                # aggregation drops them and they never reach the H5.
                "ev_charging": solution.get('ev_charging'),
                "ev_v2g": solution.get('ev_v2g'),
                "ev_soc": solution.get('ev_soc'),
                "ev_loss": solution.get('ev_loss'),
                # Electrolyzers [electrolyzer x bus x hour]: MW drawn, kg/h H2
                "electrolyzer_power": solution.get('electrolyzer_power'),
                "electrolyzer_h2": solution.get('electrolyzer_h2'),
                # Battery spillage [bat x bus x hour], inertia deficit [hour]
                "bat_spillage": solution.get('bat_spillage'),
                "loss_of_inertia": solution.get('loss_of_inertia'),
                # Reservoir hydro [gen x bus x hour] (level: hour+1 columns)
                "reservoir_level": solution.get('reservoir_level'),
                "reservoir_spillage": solution.get('reservoir_spillage'),
                "reservoir_pump": solution.get('reservoir_pump'),
                # N-1 security: duals, binding contingencies, security cost
                "n1_gen_reserve_duals": solution.get('n1_gen_reserve_duals'),
                "n1_trans_reserve_duals": solution.get('n1_trans_reserve_duals'),
                "n1_binding_contingencies": solution.get('n1_binding_contingencies'),
                "n1_security_cost": solution.get('n1_security_cost', 0.0),
                # Scalars
                "load_shed_total": solution.get('load_shed_total', 0.0),
                "total_curtailment": solution.get('total_curtailment', 0.0),
                "re_penetration": solution.get('re_penetration', 0.0),
                "total_co2": solution.get('total_co2', 0.0),
                "total_generation": solution.get('total_generation', 0.0),
                "total_demand": solution.get('total_demand', 0.0),
                "total_losses": solution.get('total_losses', 0.0),
                # Granular cost decomposition (capex/opex/fuel/O&M/penalties).
                # Built by Julia extract_solution → CostBreakdown and mapped in
                # converters.py; accumulated across windows and written to the
                # H5 cost_breakdown / global/cost_breakdown groups.
                "cost_breakdown": solution.get('cost_breakdown'),
                # Per system of re_cap: the renewable energy of the committed
                # steps and the energy above what the window may use (MWh)
                "re_cap_values": ps.re_growth_cap_values() if re_cap else None,
                # The year's mid-term run: that energy step by step (MWh)
                "re_cap_profile": (ps.re_growth_cap_profile()
                                   if re_cap and mid_term else None),
                # ... and its operating spending step by step ($)
                "operating_spend_profile": (
                    ps.operating_spend_profile()
                    if operating_budget is not None and mid_term else None),
                # Primary energy results (if enabled)
                "primary_energy": pe_results,
            }

            # ── AC Power Flow Verification (UC mode only) ──
            # Runs when power_flow_mode is "dcopf_ac_verify" (new) or
            # ac_power_flow.enabled is True (legacy)
            pf_mode = getattr(system_config, 'power_flow_mode', 'dcopf')
            ac_cfg = getattr(system_config, 'ac_power_flow', None)
            run_ac_verify = (
                (pf_mode == "dcopf_ac_verify") or
                (ac_cfg and ac_cfg.enabled)
            )
            if (run_ac_verify
                    and ps_mode == "unit_commitment"
                    and ps._jl_input.network.num_buses > 1):
                result["ac_power_flow"] = self._run_ac_verification(
                    ps, system_config, k, window, year
                )

            # Energy balance of the committed steps (MWh), with the terms of
            # the power balance. Reserves are headroom, not energy, so they
            # are not in it; transmission losses are reported on their own.
            tres = max(1.0, float(mid_term_step_hours if mid_term else
                                  getattr(self.config.temporal, 'resolution_hours', 1) or 1))

            def _mwh(arr):
                if arr is None:
                    return 0.0
                a = np.asarray(arr, dtype=float)
                return float(np.nansum(a[..., :k])) * tres if a.ndim else 0.0

            gen_sum = _mwh(solution.get('gen_output'))
            ls_sum = (_mwh(solution.get('load_shed'))
                      + _mwh(solution.get('unattached_load_shed')))
            bd_sum = _mwh(solution.get('bat_discharge'))
            bc_sum = _mwh(solution.get('bat_charge'))
            ev_ch_sum = _mwh(solution.get('ev_charging'))
            ev_v2g_sum = _mwh(solution.get('ev_v2g'))
            elz_sum = _mwh(solution.get('electrolyzer_power'))
            pump_sum = _mwh(solution.get('reservoir_pump'))
            dem_sum = (float(np.nansum(np.asarray(demand, dtype=float)[:k])) * tres
                       if demand is not None else 0.0)
            rooftop_sum = (float(np.nansum(np.asarray(rooftop_generation, dtype=float)[:k])) * tres
                           if rooftop_generation is not None else 0.0)
            loss_sum = float(solution.get('total_losses', 0.0) or 0.0)

            supply = gen_sum + bd_sum + ev_v2g_sum + ls_sum + rooftop_sum
            consumption = dem_sum + bc_sum + ev_ch_sum + elz_sum + pump_sum + loss_sum

            gap = supply - consumption
            gap_pct = abs(gap) / consumption * 100 if consumption > 0 else 0
            loss_pct = loss_sum / supply * 100 if supply > 0 else 0

            # Concise balance line for every window (matches Julia @info)
            logger.debug(
                f"{label} solved: obj=${result['objective']:,.0f} | "
                f"energy balance (MWh): supply={supply:.1f} use={consumption:.1f} "
                f"gap={gap:.1f} ({gap_pct:.2f}%) | losses={loss_sum:.1f} ({loss_pct:.2f}%) | "
                f"gen={gen_sum:.1f} ls={ls_sum:.1f} bat={bd_sum - bc_sum:.1f} ev={ev_v2g_sum - ev_ch_sum:.1f}"
            )

            # Detailed balance for first 3 windows per year
            if window < 3:
                logger.debug(
                    f"  BALANCE W{window} detail (MWh): "
                    f"gen={gen_sum:.1f} bat_dch={bd_sum:.1f} ev_v2g={ev_v2g_sum:.1f} "
                    f"ls={ls_sum:.1f} rooftop={rooftop_sum:.1f} | "
                    f"dem={dem_sum:.1f} bat_ch={bc_sum:.1f} ev_ch={ev_ch_sum:.1f} "
                    f"electrolyzer={elz_sum:.1f} pump={pump_sum:.1f} losses={loss_sum:.1f}"
                )
                # Log per-generator output
                go = solution.get('gen_output')
                if go is not None:
                    for g, name in enumerate(self._gen_names):
                        if g < go.shape[0]:
                            g_sum = float(np.sum(go[g]))
                            g_max = float(np.max(go[g]))
                            logger.debug(f"  GEN W{window} [{g}] {name}: sum={g_sum:.2f} max={g_max:.2f} MW")
            return result

        except Exception as e:
            logger.error(f"{label} failed: {e}", exc_info=True)
            return None

    def _run_ac_verification(
        self,
        ps: PowerSystemAdapter,
        sys_cfg: SystemConfig,
        steps: int,
        window: int,
        year: int,
    ) -> dict:
        """
        Newton-Raphson AC power flow of the solved window at the committed
        steps that ``ac_power_flow.check_hours`` selects.

        Args:
            ps: Solved PowerSystemAdapter instance (model must be solved)
            sys_cfg: System configuration
            steps: Committed steps of the window (its look-ahead left out)
            window: Window index (for logging)
            year: Current year (for logging)

        Returns:
            The buses and branches of the verified network, the voltage
            limits, and ``series``: the per-step results
            (:data:`esfex.io.ac_verification.SERIES`) over *steps*.
        """
        from esfex.bridge.julia_setup import get_esfex_module

        ESFEX = get_esfex_module()
        ac_cfg = sys_cfg.ac_power_flow

        # Create Julia ACPowerFlowConfig
        jl_ac_config = ESFEX.ACPowerFlowConfig(
            max_iterations=ac_cfg.max_iterations,
            tolerance=ac_cfg.tolerance,
            base_mva=ac_cfg.base_mva,
            voltage_min_pu=ac_cfg.voltage_min_pu,
            voltage_max_pu=ac_cfg.voltage_max_pu,
        )

        # Extract Julia PowerSystemResult struct (needed by run_ac_power_flow)
        jl_result = ESFEX.extract_solution(ps._jl_model, ps._jl_vars, ps._jl_input)

        if ac_cfg.check_hours == "all":
            check = range(steps)
        elif ac_cfg.check_hours == "peak":
            # The step with the most generation
            generation = np.asarray(jl_result.gen_output)[..., :steps]
            check = [int(np.argmax(generation.sum(axis=(0, 1))))]
        else:  # "sample"
            check = range(0, steps, max(1, steps // ac_cfg.sample_count))[:ac_cfg.sample_count]

        # The network the dispatch solved (reduced with network_reduction),
        # branches in the order of the power flow's: lines, then transformers
        network = ps._jl_input.network
        bus_id = ps.bus_ids
        lines = list(ESFEX.network_lines(network))
        trafos = list(network.transformers)
        ends = [(int(b.from_node) - 1, int(b.to_node) - 1) for b in lines + trafos]
        # A line of the adjacency matrix has no id: its two buses
        names = [str(ln.line_id) for ln in lines] + [str(tr.name) for tr in trafos]

        series = ac_verification.empty_series(steps, len(bus_id), len(ends))
        for t in check:
            series["converged"][t] = 0.0
            try:
                ac = ESFEX.run_ac_power_flow(ps._jl_input, jl_result, jl_ac_config, t + 1)
            except Exception as e:
                logger.warning(f"AC PF failed for step {t + 1} (y{year}/w{window}): {e}")
                continue
            series["max_mismatch"][t] = float(ac.max_mismatch)
            if not bool(ac.converged):
                continue
            series["converged"][t] = 1.0
            series["losses"][t] = float(ac.total_p_losses)
            series["voltage_violations"][t] = len(ac.voltage_violations)
            series["branch_overloads"][t] = len(ac.line_overloads)
            series["voltage_magnitude"][:, t] = np.asarray(ac.voltage_magnitude)
            series["voltage_angle"][:, t] = np.asarray(ac.voltage_angle)
            series["branch_flow"][:, t] = np.asarray(ac.s_flow)

        return {
            "voltage_min_pu": ac_cfg.voltage_min_pu,
            "voltage_max_pu": ac_cfg.voltage_max_pu,
            "bus_id": bus_id,
            "branch_id": [name or f"{bus_id[i]}-{bus_id[j]}"
                          for name, (i, j) in zip(names, ends)],
            "branch_type": ["dc_line" if ln.current_type == "DC" else "line" for ln in lines]
                           + ["transformer"] * len(trafos),
            "branch_from_bus": [i for i, _ in ends],
            "branch_to_bus": [j for _, j in ends],
            "branch_rating": [float(ln.capacity_mw) for ln in lines]
                             + [float(tr.rated_power_mva) for tr in trafos],
            "series": series,
        }

    @staticmethod
    def _report_ac_verification(year: int, ver: dict) -> None:
        """One line on the year's AC verification: a warning when a power flow
        did not converge or a limit is exceeded."""
        t = ac_verification.totals(ver)
        failed = t["steps_checked"] - t["steps_converged"]
        bad = failed or t["steps_with_voltage_violations"] or t["steps_with_overloads"]
        voltages = (f", voltages {t['lowest_voltage']:.3f}-{t['highest_voltage']:.3f} p.u."
                    if "lowest_voltage" in t else "")
        loading = (f", highest loading {t['highest_loading']:.0%}"
                   if "highest_loading" in t else "")
        logger.log(
            logging.WARNING if bad else logging.INFO,
            f"Year {year} AC power flow verification: {t['steps_converged']} of "
            f"{t['steps_checked']} steps checked converged; voltage limits exceeded in "
            f"{t['steps_with_voltage_violations']}, branch ratings in "
            f"{t['steps_with_overloads']}{voltages}{loading}.")

    def _apply_master_builds(self, investments: dict[str, float]) -> None:
        """Add one year's master builds (transmission, converters) to the
        dispatch's network. The values are that year's increments, so every
        year must pass here once, also the years the dispatch skips."""
        if investments:
            self._apply_transfer_investments(investments)
            self._apply_converter_investments(investments)

    def _apply_converter_investments(self, investments: dict[str, float]) -> None:
        """Add the converter capacity the master built this year to the
        dispatch's converters (``converter_investment_{acdc|freq}_{c}`` keys,
        MW). Converters do not age, so the capacity stays for later years.
        The master and the dispatch list the converters in the same order.
        """
        for key, value in investments.items():
            kind, idx = _converter_investment_key(key)
            if kind is None:
                continue
            convs = getattr(self.primary_system, f"{kind}_converters", None) or []
            if idx < len(convs):
                convs[idx].rated_power_mva += float(value)
                logger.debug(f"Converter {convs[idx].name}: +{value:.1f} MW built")

    def _apply_transfer_investments(self, investments: dict[str, float]) -> None:
        """Apply transmission investment decisions to the network, and raise
        the limits of the transmission interfaces they are on."""
        with _growing_interfaces(self.primary_system):
            self._build_transfer_investments(investments)

    def _build_transfer_investments(
        self,
        investments: dict[str, float],
    ) -> None:
        """Add transmission investment decisions to the network.

        Updates BOTH:
        1. ``primary_system.nodes.nodes_connections`` (legacy adjacency
           matrix, still used by master DC-OPF).
        2. ``primary_system.transmission_lines_geo`` capacities — without
           this the operational bus-level DC-OPF never sees the master's
           transmission investments and continues to shed at the same
           rate it did before the investment, defeating the master's
           cost-minimisation rationale.
        3. The ``rated_power_mva`` of the transformers of a corridor with
           no line: the master counts what it builds there on their limit.

        The master's indices are its own buses. When the master is
        node-level (one bus per node, the merged multi-node case) the
        additional MW of a node pair ``(i, j)`` is distributed proportionally
        across the bus-level lines connecting those nodes. When the master
        shares the operational bus network (single-node systems), it goes to
        the lines joining exactly those two buses. With no such line it goes
        to the transformers joining them, in proportion to their rating
        (``_add_build``); with neither, the value is retained only in the
        node adjacency matrix.

        Args:
            investments: Investment dict from master problem, may contain
                keys like ``transfer_investment_I_J``.
        """
        num_nodes = self._num_nodes
        conn = np.array(self.primary_system.nodes.nodes_connections).reshape(
            num_nodes, num_nodes,
        )
        # Pre-index bus → node for the operational system once.
        sys_op = self.primary_system
        buses_op = sys_op.buses or []
        bus_to_node_op = {i: b.parent_node for i, b in enumerate(buses_op)}
        # Group inter-node lines by node pair (sorted) and pre-compute
        # the current sum of their capacities for proportional scaling.
        from collections import defaultdict
        lines_by_pair: dict[tuple[int, int], list] = defaultdict(list)
        for ln in (sys_op.transmission_lines_geo or []):
            fb, tb = ln.from_bus, ln.to_bus
            if fb is None or tb is None:
                continue
            if fb not in bus_to_node_op or tb not in bus_to_node_op:
                continue
            ni, nj = bus_to_node_op[fb], bus_to_node_op[tb]
            if ni == nj:
                continue  # intra-node line — master invests on inter-node corridor
            key = (min(ni, nj), max(ni, nj))
            lines_by_pair[key].append(ln)

        # Master bus index → node, and whether the master indexes the
        # operational buses themselves.
        master_buses = self.master_system.buses or []
        bus_level = self.master_system is sys_op and bool(buses_op)

        def _master_node(idx: int) -> int:
            return master_buses[idx].parent_node if idx < len(master_buses) else idx

        lines_by_buses: dict[tuple[int, int], list] = defaultdict(list)
        if bus_level:
            for ln in (sys_op.transmission_lines_geo or []):
                fb, tb = ln.from_bus, ln.to_bus
                if fb is not None and tb is not None and fb != tb:
                    lines_by_buses[(min(fb, tb), max(fb, tb))].append(ln)
        # Transformers of each corridor: bus pairs on a bus-level master,
        # node pairs otherwise
        corridor_transformers = transformers_by_pair(sys_op, by_node=not bus_level)

        # One value per corridor: when both i→j and j→i exist the master
        # holds them equal and its line capacity counts one of them.
        corridors = corridor_builds(investments)

        applied = 0
        scaled_bus_lines = 0
        scaled_transformers = 0
        for (i_bus, j_bus), value in corridors.items():
            i_idx, j_idx = _master_node(i_bus), _master_node(j_bus)
            if 0 <= i_idx < num_nodes and 0 <= j_idx < num_nodes:
                if i_idx != j_idx:
                    conn[i_idx, j_idx] += value
                    conn[j_idx, i_idx] += value
                applied += 1
                # Mirror into the bus-level lines of the same corridor, in
                # proportion to their capacity (equally when they have none);
                # with no line, into its transformers.
                pair = ((i_bus, j_bus) if bus_level
                        else (min(i_idx, j_idx), max(i_idx, j_idx)))
                lines = (lines_by_buses if bus_level else lines_by_pair).get(pair, [])
                transformers = corridor_transformers.get(pair, [])
                if lines:
                    _add_build(lines, "capacity_mw", value)
                    scaled_bus_lines += len(lines)
                elif transformers:
                    _add_build(transformers, "rated_power_mva", value)
                    scaled_transformers += len(transformers)
        if applied > 0:
            new_conn = conn.flatten().tolist()
            self.primary_system.nodes.nodes_connections = new_conn
            self.master_system.nodes.nodes_connections = new_conn
            logger.debug(
                f"Applied {applied} transmission investments to adjacency matrix "
                f"({scaled_bus_lines} bus-level lines, "
                f"{scaled_transformers} transformers scaled)"
            )

    def _rebuild_unit_names(self, units_config: dict[str, Any],
                            year_offset: int = 0) -> None:
        """Rebuild generator/battery name lists from units_config.

        Must replicate the EXACT same ordering and filtering as the
        PowerSystemAdapter._create_input() method, so that name indices
        match the Julia solver output indices.

        Order:
          1. Original generators (from sys.generators)
          2. Virtual generators (from units_config, not in sys.generators)
          3. Original batteries (from sys.batteries)
          4. Virtual batteries (from units_config, not in sys.batteries)

        Also records each unit's MW in service per node in the dispatch's
        year (*year_offset* = years since the base year), for the export:
        the units the master built have no config in the results file, and
        the configured ``rated_power`` of an existing unit ignores its
        retirement, life extension and degradation.
        """
        sys = self.primary_system
        num_nodes = self._num_nodes

        def existing(key, unit, power_key, degrade):
            data = units_config.get(key) or unit.model_dump()
            return existing_power_in_service(data, power_key, num_nodes,
                                             year_offset, degrade=degrade)

        # --- Generator names + parallel fuel list ---
        # _gen_fuels mirrors _gen_names index-for-index so the export
        # can stamp each generation dataset with ``attrs["fuel"]`` and
        # the dashboard can bucket by fuel without parsing plant names.
        gen_names: list[str] = []
        gen_fuels: list[str] = []
        gen_renewable: list[bool] = []
        gen_in_service: list = []
        # Units per node (clustered unit commitment): what gen_status counts
        gen_units: list = []
        # Committed in unit commitment (see is_committed_unit)
        gen_committed: list[bool] = []
        # 1) Original generators (same order as sys.generators iteration)
        for key, gen in sys.generators.items():
            gen_names.append(gen.name if hasattr(gen, 'name') else key)
            gen_fuels.append(str(getattr(gen, 'fuel', '') or ''))
            gen_renewable.append(gen.type == "Renewable")
            gen_committed.append(is_committed_unit(
                gen.type, gen.fuel, getattr(gen, 'reservoir_capacity', None)))
            gen_in_service.append(existing(key, gen, "rated_power", True))
            data = units_config.get(key) or {}
            gen_units.append([int(n) for n in _per_node_list(
                data.get("num_units") or getattr(gen, "num_units", None) or [1],
                num_nodes, 1)])

        # 2) Virtual generators from units_config (matching adapter filter)
        for key, vdata in units_config.items():
            if key in sys.generators:
                continue
            if vdata.get("_type") == "battery" or vdata.get("type") == "Storage":
                continue
            if "rated_power" not in vdata:
                continue
            rp = vdata["rated_power"]
            if not rp or max(rp) < 0.01:
                continue
            gen_names.append(vdata.get("name", key))
            # Investment gens carry their technology's fuel in vdata
            # (populated when they were synthesised from a tech).
            gen_fuels.append(str(vdata.get("fuel", "") or ""))
            gen_renewable.append(vdata.get("type") == "Renewable")
            gen_committed.append(is_committed_unit(
                vdata.get("type", ""), vdata.get("fuel", ""),
                vdata.get("reservoir_capacity")))
            gen_in_service.append(self._unit_power_by_node(vdata, rp))
            # Units at the buses that hold capacity, summed per node
            units = _per_node_list(vdata.get("num_units") or [1], len(rp), 1)
            gen_units.append([int(round(v)) for v in self._unit_power_by_node(
                vdata, [u if p > 0 else 0 for u, p in zip(units, rp)])])

        # --- Battery names ---
        bat_names = []
        bat_in_service: list = []
        # 1) Original batteries (same order as sys.batteries iteration);
        # their fixed O&M is on the rated (not degraded) discharge power
        for key, bat in sys.batteries.items():
            bat_names.append(bat.name if hasattr(bat, 'name') else key)
            bat_in_service.append(existing(key, bat, "MaxDischargePower", False))

        # 2) Virtual batteries from units_config (matching adapter filter)
        for key, vdata in units_config.items():
            if key in sys.batteries:
                continue
            if vdata.get("_type") != "battery" and vdata.get("type") != "Storage":
                continue
            cap = vdata.get("capacity", [])
            charge_pow = vdata.get("MaxChargePower", [])
            if not cap or (max(cap) < 0.01 and max(charge_pow) < 0.01):
                continue
            bat_names.append(vdata.get("name", key))
            # Fixed O&M is on the rated power (as for the original
            # batteries): a built battery's power is degraded by the master
            # (_build_config_from_cumulative keeps the rated power)
            bat_in_service.append(self._unit_power_by_node(
                vdata, vdata.get("_rated_discharge_power")
                or vdata.get("MaxDischargePower", charge_pow)))

        # Homonyms get a " (N)" suffix (HDF5 needs unique dataset names);
        # order and length are kept, so the fuel list stays index-aligned.
        self._gen_names = unique_unit_names(gen_names)
        self._gen_fuels = list(gen_fuels)
        self._gen_renewable = gen_renewable
        self._gen_committed = gen_committed
        self._gen_in_service_mw = gen_in_service
        self._gen_num_units = gen_units
        self._bat_names = unique_unit_names(bat_names)
        self._bat_in_service_mw = bat_in_service

    def _unit_power_by_node(self, vdata: dict, power) -> list[float]:
        """Per-node MW of a virtual unit's ``power`` list, which is per bus
        when the unit carries ``_is_per_bus`` (summed onto the buses' parent
        nodes) and per node otherwise."""
        num_nodes = self._num_nodes
        values = [float(v) for v in (power or [])]
        buses = self._buses_of_unit(vdata, len(values))
        if buses is None:
            return _pad_zeros(values, num_nodes)[:num_nodes]
        out = [0.0] * num_nodes
        for b, v in zip(buses, values):
            if 0 <= b.parent_node < num_nodes:
                out[b.parent_node] += v
        return out

    def _buses_of_unit(self, vdata: dict, size: int) -> Optional[list]:
        """The buses a virtual unit's lists of *size* values follow, or None
        when they are per node."""
        buses = getattr(self.primary_system, "buses", None) or []
        if not vdata.get("_is_per_bus") or size != len(buses):
            return None
        from esfex.bridge.converters import node_bus_mapping_required
        return buses if node_bus_mapping_required(buses, self._num_nodes) else None

    # ------------------------------------------------------------------
    # System-unit mapping (for per-system HDF5 export)
    # ------------------------------------------------------------------

    def _build_system_unit_mapping(self) -> dict[str, dict]:
        """Map generators/batteries to their owning subsystem.

        Uses name prefixes (``"Island/Solar PV"``,
        ``"Investment Mainland/Solar PV"``) to assign each unit in
        ``self._gen_names`` / ``self._bat_names`` to the correct system.

        Returns
        -------
        dict
            ``{system_name: {"gen_indices": [...], "bat_indices": [...],
            "gen_names": [...], "bat_names": [...],
            "node_offset": int, "node_count": int}}``
        """
        if not self._system_node_offsets or len(self._system_node_offsets) <= 1:
            # Single system — everything belongs to it
            sname = list(self._system_node_offsets.keys())[0] if self._system_node_offsets else self.system_name
            sys_cfg = self.config.systems.get(sname, None)
            nn = (sys_cfg.nodes.num_nodes if sys_cfg else
                  self.primary_system.nodes.num_nodes) or 1
            return {
                sname: {
                    "gen_indices": list(range(len(self._gen_names))),
                    "bat_indices": list(range(len(self._bat_names))),
                    "gen_names": list(self._gen_names),
                    "bat_names": list(self._bat_names),
                    "node_offset": 0,
                    "node_count": nn,
                }
            }

        sys_names = list(self._system_node_offsets.keys())

        # Compute node counts from offsets + total
        total_nodes = self.primary_system.nodes.num_nodes or 1
        sys_info: dict[str, dict] = {}
        for i, sname in enumerate(sys_names):
            off = self._system_node_offsets[sname]
            if i + 1 < len(sys_names):
                cnt = list(self._system_node_offsets.values())[i + 1] - off
            else:
                cnt = total_nodes - off
            sys_info[sname] = {
                "gen_indices": [], "bat_indices": [],
                "gen_names": [], "bat_names": [],
                "node_offset": off, "node_count": cnt,
            }

        def _match_system(name: str) -> str | None:
            """Extract system name from unit display name."""
            # Strip "Investment " prefix if present
            clean = name
            if clean.startswith("Investment "):
                clean = clean[len("Investment "):]
            # Try prefix before "/"
            if "/" in clean:
                prefix = clean.split("/")[0]
                if prefix in sys_info:
                    return prefix
            # Fallback: check all system names as substring
            for sn in sys_names:
                if sn in name:
                    return sn
            return None

        # Assign generators
        for g_idx, gname in enumerate(self._gen_names):
            sys = _match_system(gname)
            if sys:
                sys_info[sys]["gen_indices"].append(g_idx)
                sys_info[sys]["gen_names"].append(gname)
            else:
                # Fallback: assign to first system
                sys_info[sys_names[0]]["gen_indices"].append(g_idx)
                sys_info[sys_names[0]]["gen_names"].append(gname)

        # Assign batteries
        for b_idx, bname in enumerate(self._bat_names):
            sys = _match_system(bname)
            if sys:
                sys_info[sys]["bat_indices"].append(b_idx)
                sys_info[sys]["bat_names"].append(bname)
            else:
                sys_info[sys_names[0]]["bat_indices"].append(b_idx)
                sys_info[sys_names[0]]["bat_names"].append(bname)

        return sys_info

    def _build_config_from_cumulative(
        self,
        base_units_config: dict[str, Any],
        year_caps: dict[str, dict],
        year_offset: Optional[int] = None,
    ) -> dict[str, Any]:
        """
        Build units config from MasterProblem's cumulative capacities.

        Uses the MasterProblem's correctly computed cumulative capacity which
        accounts for:
        - Existing units: age-based retirement + degradation, and the
          capacity the master keeps past the lifetime (life extension)
        - Investments: each with its own age tracking (NOT retired when
          the original unit retires)

        The dispatch retires a unit at the end of its ``life_time``; the
        units whose capacity comes from the master get no end of life there
        (the master already decided it).

        Args:
            base_units_config: Original units config (for structure/metadata)
            year_caps: {'gen': {julia_g_idx: np.array(per_bus)},
                        'bat': {julia_b_idx: np.array(per_bus)},
                        'bat_power': {julia_b_idx: np.array(per_bus)},
                        'tech' / 'bat_tech_power' / 'bat_tech_capacity':
                            {julia_t_idx: np.array(per_bus)}, in service
                            (each build degraded by its age),
                        'bat_tech_power_rated' (optional): the battery
                            power undegraded, its fixed O&M base}
            year_offset: Years since the first planning year (the dispatch's
                ``year - base_year``). With it, an existing battery past its
                lifetime gets the power and energy the master keeps.
        """
        updated = deepcopy(base_units_config)

        # Build bus_to_node mapping (needed whenever the bus list is not the
        # identity mapping over nodes, including fewer-buses-than-nodes).
        from esfex.bridge.converters import node_bus_mapping_required
        sys = self.primary_system
        num_nodes = sys.nodes.num_nodes or 1
        buses = sys.buses or []
        num_buses = len(buses) if buses else num_nodes
        if node_bus_mapping_required(buses, num_nodes):
            bus_to_node = [b.parent_node for b in buses]
        else:
            bus_to_node = None

        # Map gen/bat indices to unit keys
        gen_idx_to_key = {}
        bat_idx_to_key = {}
        gen_idx = 0
        bat_idx = 0
        for unit_key, unit_data in updated.items():
            if unit_data.get("_type") == "battery" or unit_data.get("type") == "Storage":
                bat_idx_to_key[bat_idx] = unit_key
                bat_idx += 1
            else:
                gen_idx_to_key[gen_idx] = unit_key
                gen_idx += 1

        # Apply generator cumulative capacities
        # The MasterProblem's cumulative capacity already includes:
        # - Age-based retirement (existing units set to 0 when age >= lifetime)
        # - Degradation ((1 - deg_rate)^age for existing, per-investment for new)
        # - Investment accumulation (each with its own age tracking)
        # So we must ZERO OUT degradation_rate and initial_age to prevent
        # power_system.jl from applying them again (double degradation/retirement).
        gen_caps = year_caps.get('gen', {})
        for g_jl, bus_caps in gen_caps.items():
            py_idx = int(g_jl) - 1  # Julia 1-based → Python 0-based
            unit_key = gen_idx_to_key.get(py_idx)
            if unit_key and unit_key in updated:
                # Per master location (bus or node): per node here
                node_caps = self._master_values_by_node(bus_caps, num_nodes)
                updated[unit_key]["rated_power"] = node_caps.tolist()
                # Whole units of the original size left of that capacity
                base = base_units_config[unit_key]
                units = _per_node_list(base.get("num_units") or [1], num_nodes, 1)
                rated0 = _per_node_list(base.get("rated_power") or [], num_nodes)
                deg = _per_node_list(base.get("degradation_rate") or [], num_nodes)
                age0 = _per_node_list(base.get("initial_age") or [], num_nodes, 0)
                updated[unit_key]["num_units"] = [
                    units_in_service(units[n], float(rated0[n]), float(node_caps[n]),
                                     float(deg[n]), float(age0[n]) + (year_offset or 0))
                    for n in range(num_nodes)]
                # Prevent double degradation/retirement in power_system.jl:
                # the master's capacity already holds both (and the life
                # extension), so no degradation and no end of life here
                updated[unit_key]["degradation_rate"] = [0.0] * num_nodes
                updated[unit_key]["initial_age"] = [0] * num_nodes
                updated[unit_key]["life_time"] = [999] * num_nodes

        if year_offset is not None:
            self._apply_master_battery_life(updated, year_caps, year_offset,
                                            bus_to_node, num_nodes)

        # Reservoir capacity the master built up to this year (MWh per node,
        # see _add_reservoir_caps) is existing capacity for the dispatch
        for (g, node), mwh in year_caps.get('reservoir', {}).items():
            unit_key = gen_idx_to_key.get(int(g))
            if unit_key in updated and 0 <= node < num_nodes:
                cap = _pad_zeros(updated[unit_key].get("reservoir_capacity"), num_nodes)
                cap[node] += float(mwh)
                updated[unit_key]["reservoir_capacity"] = cap

        # Existing batteries within their lifetime keep the dispatch's own
        # degradation (the master degrades them alike); past it they hold
        # what the master keeps (_apply_master_battery_life).

        # Create virtual generators from technology investments
        # Keep per-bus arrays so virtual generators inject at the correct buses
        # (where the master problem decided to invest).
        tech_caps = year_caps.get('tech', {})
        tech_keys = list(self.primary_system.technologies.keys())

        # Master granularity (_master_on_buses, not the array length): a
        # node-level master (the merged master network, one bus per node)
        # returns per-node arrays, laid out below on the bus-level
        # operational network; a bus-level master (the master solves on the
        # operational buses themselves) returns per-bus arrays.
        master_per_node = bus_to_node is not None and not self._master_on_buses()
        first_bus_of_node: dict[int, int] | None = None
        node_buses_map: dict[int, list[int]] | None = None
        if master_per_node or bus_to_node is not None:
            first_bus_of_node = {}
            node_buses_map = {}
            for b_idx, b in enumerate(buses):
                first_bus_of_node.setdefault(b.parent_node, b_idx)
                node_buses_map.setdefault(b.parent_node, []).append(b_idx)

        for t_jl, bus_caps in tech_caps.items():
            t_py = int(t_jl) - 1  # Julia 1-based → Python 0-based
            if t_py < len(tech_keys):
                tech_key = tech_keys[t_py]
                tech = self.primary_system.technologies[tech_key]

                bus_arr = np.array(bus_caps)
                if master_per_node:
                    # The master plans per-node capacity assuming copper-plate
                    # within the node. The operational enforces bus-level
                    # transmission, so the placement of that per-node capacity
                    # onto buses matters. Distribute it by demand_fraction so
                    # capacity co-locates with the node's load — this keeps the
                    # node self-serving (no intra-node transformer binds), which
                    # is what the master's copper-plate assumption implies.
                    # Even-split (the previous behavior) stranded capacity on
                    # non-demand buses, leaving the demand bus transformer-limited
                    # and shedding load (e.g. Pinar bus304, fed by one 250 MVA
                    # transformer while carrying 100% of the node's demand).
                    # Fall back to even-split when the node carries no demand.
                    bus_rated = [0.0] * num_buses
                    for n_idx in range(min(len(bus_arr), num_nodes)):
                        v = float(bus_arr[n_idx])
                        if v <= 0:
                            continue
                        node_buses = node_buses_map.get(n_idx, [])
                        if not node_buses:
                            continue
                        dfracs = [
                            max(0.0, float(getattr(buses[b], 'demand_fraction', 0.0) or 0.0))
                            for b in node_buses
                        ]
                        dtot = sum(dfracs)
                        if dtot > 0:
                            for b_idx, df in zip(node_buses, dfracs):
                                bus_rated[b_idx] = v * df / dtot
                        else:
                            per_bus = v / len(node_buses)
                            for b_idx in node_buses:
                                bus_rated[b_idx] = per_bus
                else:
                    bus_rated = list(bus_arr[:num_buses])
                    # Pad to num_buses if shorter
                    while len(bus_rated) < num_buses:
                        bus_rated.append(0.0)

                if max(bus_rated) <= MIN_BUILD:
                    continue

                # The technology's per-node properties, per bus
                def _rep(arr, default=0.0):
                    return _node_values_on_buses(arr, num_buses, bus_to_node, default)

                def _rep_curve(curves, n=num_buses):
                    # The technology's per-node bidding curves, per bus. A
                    # bus whose node has no curve gets a flat one (its
                    # fuel_cost). None when the technology has no curve.
                    if not curves:
                        return None
                    if len(curves) == 1:
                        return [curves[0]] * n
                    out = []
                    for _b in range(n):
                        _nidx = bus_to_node[_b] if bus_to_node is not None else _b
                        out.append(curves[_nidx] if _nidx < len(curves)
                                   else CostCurveConfig())
                    return out

                vgen_key = f"inv_{tech_key}"
                updated[vgen_key] = {
                    **technology_unit_fields(tech, _rep, _rep_curve),
                    "rated_power": bus_rated,
                    # Units of the technology's unit_size at each bus
                    "num_units": [units_of_capacity(float(p), float(u)) for p, u in
                                  zip(bus_rated, _rep(tech.unit_size, 0.0))],
                    "Availability": tech.availability_file,
                    # Already degraded by master problem — prevent double degradation
                    "degradation_rate": [0.0] * num_buses,
                    "initial_age": [0] * num_buses,
                    "life_time": [999] * num_buses,
                    "invest_cost": [0.0] * num_buses,
                    "decommissioning_cost": [0.0] * num_buses,
                    "_is_per_bus": True,  # Flag: arrays are already per-bus
                }
                logger.debug(f"Virtual generator: {vgen_key} ({tech.name}) → {bus_rated} MW (per-bus)")

        # Create virtual batteries from battery technology investments
        # Keep per-bus arrays so virtual batteries inject at the correct buses.
        # Same per-node→per-bus expansion as virtual generators when the
        # master ran on a node-level network.
        bat_tech_pow_caps = year_caps.get('bat_tech_power', {})
        bat_tech_cap_caps = year_caps.get('bat_tech_capacity', {})
        bat_tech_rated_caps = year_caps.get('bat_tech_power_rated', {})
        bat_tech_keys = list(self.primary_system.battery_technologies.keys())
        bat_master_per_node = bus_to_node is not None and not self._master_on_buses()
        if bat_master_per_node and first_bus_of_node is None:
            first_bus_of_node = {}
            for b_idx, b in enumerate(buses):
                first_bus_of_node.setdefault(b.parent_node, b_idx)
        for bt_jl in set(list(bat_tech_pow_caps.keys()) + list(bat_tech_cap_caps.keys())):
            bt_py = int(bt_jl) - 1
            if bt_py < len(bat_tech_keys):
                bt_key = bat_tech_keys[bt_py]
                bat_tech = self.primary_system.battery_technologies[bt_key]

                pow_arr = np.array(bat_tech_pow_caps.get(bt_jl, np.zeros(num_buses)))
                cap_arr = np.array(bat_tech_cap_caps.get(bt_jl, np.zeros(num_buses)))

                if bat_master_per_node:
                    # Distribute per-node battery power/energy by demand_fraction
                    # so storage co-locates with the node's load (same rationale
                    # as the generator placement above: the master is per-node
                    # copper-plate, so storage must sit at the demand bus to be
                    # usable without binding the node's internal transformer).
                    # Fall back to the node's first bus when it carries no demand.
                    bus_pow = [0.0] * num_buses
                    bus_cap = [0.0] * num_buses
                    for n_idx in range(num_nodes):
                        v_pow = float(pow_arr[n_idx]) if n_idx < len(pow_arr) else 0.0
                        v_cap = float(cap_arr[n_idx]) if n_idx < len(cap_arr) else 0.0
                        if v_pow <= 0 and v_cap <= 0:
                            continue
                        node_buses = node_buses_map.get(n_idx, []) if node_buses_map else []
                        dfracs = [
                            max(0.0, float(getattr(buses[b], 'demand_fraction', 0.0) or 0.0))
                            for b in node_buses
                        ]
                        dtot = sum(dfracs)
                        if node_buses and dtot > 0:
                            for b_idx, df in zip(node_buses, dfracs):
                                bus_pow[b_idx] += v_pow * df / dtot
                                bus_cap[b_idx] += v_cap * df / dtot
                        else:
                            tgt = first_bus_of_node.get(n_idx)
                            if tgt is not None:
                                bus_pow[tgt] += v_pow
                                bus_cap[tgt] += v_cap
                else:
                    bus_pow = list(pow_arr[:num_buses])
                    bus_cap = list(cap_arr[:num_buses])
                    while len(bus_pow) < num_buses:
                        bus_pow.append(0.0)
                    while len(bus_cap) < num_buses:
                        bus_cap.append(0.0)

                if max(bus_pow) <= MIN_BUILD and max(bus_cap) <= MIN_BUILD:
                    continue

                vbat_key = f"inv_{bt_key}"
                updated[vbat_key] = {
                    **battery_technology_unit_fields(
                        bat_tech, lambda arr, default: _node_values_on_buses(
                            arr, num_buses, bus_to_node, default)),
                    "capacity": bus_cap,
                    "MaxChargePower": bus_pow,
                    "MaxDischargePower": bus_pow,
                    # Already degraded by the master (each build by its age)
                    "degradation_rate": [0.0] * num_buses,
                    "initial_age": [0] * num_buses,
                    "life_time": [999] * num_buses,
                    "invest_cost": [0.0] * num_buses,
                    "invest_max_power": [0.0] * num_buses,
                    "decommissioning_cost": [0.0] * num_buses,
                    "_is_per_bus": True,  # Flag: arrays are already per-bus
                }
                rated = bat_tech_rated_caps.get(bt_jl)
                if rated is not None:
                    # Fixed O&M on the rated power built, as the master
                    # charges it: the power above is degraded, so its
                    # fixed_cost is scaled by rated / degraded at each
                    # master location (a bus's node on a node-level master)
                    rated = np.asarray(rated, dtype=float)

                    def _om_scale(b_idx):
                        loc = bus_to_node[b_idx] if bat_master_per_node else b_idx
                        deg = float(pow_arr[loc]) if loc < len(pow_arr) else 0.0
                        rat = float(rated[loc]) if loc < len(rated) else 0.0
                        return rat / deg if deg > 0 and rat > 0 else 1.0

                    unit = updated[vbat_key]
                    unit["fixed_cost"] = [float(fc) * _om_scale(b_idx)
                                          for b_idx, fc in enumerate(unit["fixed_cost"])]
                    # The rated power per bus, recorded in the results as
                    # the battery's power for fixed O&M (_rebuild_unit_names)
                    unit["_rated_discharge_power"] = [
                        float(p) * _om_scale(b_idx) for b_idx, p in enumerate(bus_pow)]
                # DEBUG: emitted per bus → noisy at INFO. The aggregate
                # "Year X investments" log a few lines up covers the
                # milestone view.
                logger.debug(f"Virtual battery: {vbat_key} ({bat_tech.name}) → pow={bus_pow} MW, cap={bus_cap} MWh (per-bus)")

        return updated

    def _apply_master_battery_life(
        self,
        updated: dict[str, Any],
        year_caps: dict[str, dict],
        year_offset: int,
        bus_to_node: Optional[list[int]],
        num_nodes: int,
    ) -> None:
        """Existing batteries past their lifetime: the master's life extension.

        At a node where the battery's age (``initial_age`` + *year_offset*)
        has reached its ``life_time``, the master keeps
        ``year_caps['bat_power']`` MW and ``year_caps['bat']`` MWh (0 when it
        retires it). The dispatch would retire the battery there, so the node
        gets that capacity, with no degradation and no end of life. Nodes
        within the lifetime are left to the dispatch's own ageing.
        """
        pow_caps = year_caps.get('bat_power', {})
        cap_caps = year_caps.get('bat', {})
        if not pow_caps:
            return

        def to_nodes(arr) -> np.ndarray:
            return self._master_values_by_node(arr, num_nodes)

        bat_keys = [k for k, d in updated.items()
                    if d.get("_type") == "battery" or d.get("type") == "Storage"]
        for b_jl, bus_pow in pow_caps.items():
            py_idx = int(b_jl) - 1
            if not 0 <= py_idx < len(bat_keys):
                continue
            unit = updated[bat_keys[py_idx]]
            if unit.get("_is_per_bus"):
                continue
            ages = _per_node_list(unit.get("initial_age", [0]), num_nodes)
            lives = _per_node_list(unit.get("life_time", [999]), num_nodes)
            kept_pow = to_nodes(bus_pow)
            kept_cap = to_nodes(cap_caps.get(b_jl, np.zeros(len(bus_pow))))
            fields = {f: [float(x) for x in _per_node_list(unit.get(f, [0.0]), num_nodes)]
                      for f in ("MaxChargePower", "MaxDischargePower", "capacity",
                                "rated_power", "degradation_rate")}
            ages, lives = list(ages), list(lives)
            changed = False
            for n in range(num_nodes):
                base = fields["MaxDischargePower"][n]
                if base <= 0 or float(ages[n]) + year_offset < float(lives[n]):
                    continue
                share = min(1.0, kept_pow[n] / base)
                fields["MaxChargePower"][n] *= share
                fields["MaxDischargePower"][n] = float(kept_pow[n])
                fields["rated_power"][n] *= share
                fields["capacity"][n] = float(kept_cap[n])
                fields["degradation_rate"][n] = 0.0
                ages[n], lives[n] = 0, 999
                changed = True
            if changed:
                unit.update(fields)
                unit["initial_age"] = ages
                unit["life_time"] = lives

    def _initialize_hdf5(self, path: Path, num_nodes: int, num_years: int,
                         start_year: int, end_year: int):
        """Initialize HDF5 output file with legacy-compatible structure."""
        import h5py

        temporal_resolution = self.config.temporal.resolution_hours

        with h5py.File(path, "w") as f:
            # ==============================================================
            # METADATA (matching legacy structure)
            # ==============================================================
            f.attrs["creation_date"] = datetime.now().isoformat()
            f.attrs["num_nodes"] = num_nodes
            f.attrs["num_years"] = num_years
            f.attrs["export_type"] = "incremental_results"
            f.attrs["temporal_resolution_hours"] = temporal_resolution
            f.attrs["export_complete"] = False
            f.attrs["simulation_mode"] = self.config.simulation_mode
            if self.config.simulation_mode == "development":
                f.attrs["planning_mode"] = str(getattr(
                    self.config.master_problem, "planning_mode", "perfect_foresight"))
            f.attrs["years_range"] = f"{start_year}-{end_year - 1}"
            # What produced the file, for readers such as `esfex summary`
            try:
                from esfex import __version__ as _esfex_version
            except ImportError:
                _esfex_version = "unknown"
            f.attrs["esfex_version"] = str(_esfex_version)
            f.attrs["solver"] = str(self.config.solver.name)
            f.attrs["config_file"] = (str(Path(self.config_path).resolve())
                                      if self.config_path else "")
            if hasattr(self.config, "re_target"):
                f.attrs["target_re"] = self.config.re_target

            # Multi-system mapping: which nodes belong to which subsystem
            if self._system_node_offsets:
                f.attrs["subsystem_names"] = list(self._system_node_offsets.keys())
                f.attrs["subsystem_offsets"] = list(self._system_node_offsets.values())
                # Per-subsystem node counts
                import math
                subsys_node_counts = []
                for sname in self._system_node_offsets:
                    sys = self.config.systems[sname]
                    nn = sys.nodes.num_nodes or int(math.sqrt(len(sys.nodes.nodes_connections)))
                    subsys_node_counts.append(nn)
                f.attrs["subsystem_node_counts"] = subsys_node_counts

            # ==============================================================
            # SYSTEM CONFIGURATION (static, written once)
            # ==============================================================
            config_group = f.create_group("system_configuration")
            config_group.attrs["description"] = "System configuration data"
            # Rate of the investment annuities (the master's and the LCOE's)
            config_group.attrs["discount_rate"] = float(
                getattr(self.primary_system, "discount_rate", 0.05))

            # Store generators configuration
            gen_group = config_group.create_group("generators")
            gen_group.attrs["num_generators"] = len(self._gen_names)

            for i, (key, gen) in enumerate(self.primary_system.generators.items()):
                gen_subgroup = gen_group.create_group(f"generator_{i}")
                gen_data = gen.model_dump()
                for k, v in gen_data.items():
                    if isinstance(v, (str, int, float, bool)):
                        gen_subgroup.attrs[k] = v
                    else:
                        gen_subgroup.attrs[k] = str(v)

            # Store batteries configuration
            bat_group = config_group.create_group("batteries")
            bat_group.attrs["num_batteries"] = len(self._bat_names)

            for i, (key, bat) in enumerate(self.primary_system.batteries.items()):
                bat_subgroup = bat_group.create_group(f"battery_{i}")
                bat_data = bat.model_dump()
                for k, v in bat_data.items():
                    if isinstance(v, (str, int, float, bool)):
                        bat_subgroup.attrs[k] = v
                    else:
                        bat_subgroup.attrs[k] = str(v)

            # Store nodes configuration
            nodes_group = config_group.create_group("nodes")
            nodes_group.attrs["num_nodes"] = num_nodes
            if hasattr(self.primary_system, "nodes"):
                nodes_data = self.primary_system.nodes.model_dump()
                for k, v in nodes_data.items():
                    if isinstance(v, (str, int, float, bool)):
                        nodes_group.attrs[k] = v
                    elif isinstance(v, (list, np.ndarray)):
                        arr = np.array(v)
                        if arr.dtype.kind in ("U", "O"):
                            # String/object arrays: store as attribute
                            nodes_group.attrs[k] = str(v)
                        else:
                            nodes_group.create_dataset(k, data=arr)
                    else:
                        nodes_group.attrs[k] = str(v)

                # Store node coordinates as separate lat/lng datasets
                # (GeoCoordinate objects are dicts after model_dump, need
                # explicit extraction for the GUI results viewer)
                coords = self.primary_system.nodes.node_coordinates
                if coords:
                    lats = [c.latitude if c else 0.0 for c in coords]
                    lngs = [c.longitude if c else 0.0 for c in coords]
                    labels = [c.label or f"Node {i}" if c else f"Node {i}"
                              for i, c in enumerate(coords)]
                    nodes_group.create_dataset("latitude", data=np.array(lats))
                    nodes_group.create_dataset("longitude", data=np.array(lngs))
                    # Store node names (use labels from coordinates or node_names)
                    node_name_list = self.primary_system.nodes.node_names or labels
                    nodes_group.create_dataset(
                        "name",
                        data=np.array(node_name_list, dtype=h5py.string_dtype()),
                    )

            # Store technology investment configs (for chart investment display)
            if self.primary_system.technologies:
                tech_group = config_group.create_group("technologies")
                tech_group.attrs["num_technologies"] = len(self.primary_system.technologies)
                for i, (key, tech) in enumerate(self.primary_system.technologies.items()):
                    tg = tech_group.create_group(f"technology_{i}")
                    tg.attrs["key"] = key
                    tg.attrs["name"] = tech.name
                    tg.attrs["type"] = tech.type
                    tg.attrs["fuel"] = tech.fuel
                    tg.attrs["invest_cost"] = str(list(tech.invest_cost))
                    tg.attrs["lead_time"] = tech.lead_time
                    tg.attrs["lifetime"] = tech.lifetime
                    # Operating costs of the units the master builds from it
                    # (no generator config of their own): read by the results
                    # dashboard and the financial analysis
                    for k in _TECH_COST_ATTRS:
                        tg.attrs[k] = str(list(getattr(tech, k)))
                    if tech.color:
                        tg.attrs["color"] = tech.color

            # Store battery technology investment configs
            if self.primary_system.battery_technologies:
                bt_group = config_group.create_group("battery_technologies")
                bt_group.attrs["num_battery_technologies"] = len(
                    self.primary_system.battery_technologies
                )
                for i, (key, bt) in enumerate(
                    self.primary_system.battery_technologies.items()
                ):
                    btg = bt_group.create_group(f"battery_technology_{i}")
                    btg.attrs["key"] = key
                    btg.attrs["name"] = bt.name
                    btg.attrs["invest_cost_power"] = str(list(bt.invest_cost_power))
                    btg.attrs["invest_cost_energy"] = str(list(bt.invest_cost_energy))
                    btg.attrs["lead_time"] = bt.lead_time
                    btg.attrs["lifetime"] = bt.lifetime
                    for k in _BAT_TECH_COST_ATTRS:
                        btg.attrs[k] = str(list(getattr(bt, k)))
                    if bt.color:
                        btg.attrs["color"] = bt.color

            # Fuel price growth of the fuels block: the dispatch charges a
            # unit's fuel_cost × (1 + rate)^(year − base_year) (see
            # fuel_price_factor); the financial analysis does the same
            fg_group = config_group.create_group("fuel_price_growth")
            fg_group.attrs["base_year"] = self._fuel_price_base_year(start_year)
            for fuel_name, fuel in (getattr(self.primary_system, "fuels", None) or {}).items():
                fg_group.attrs[str(fuel_name)] = float(fuel.price_growth_rate or 0.0)
            # and each system's own, for the units named "System/unit"
            for system in getattr(self.primary_system, "merged_systems", None) or []:
                for fuel_name, fuel in system.fuels.items():
                    fg_group.attrs[f"{system.system}/{fuel_name}"] = float(
                        fuel.price_growth_rate or 0.0)

            # Store transmission line geometry for results visualization
            sys = self.primary_system
            if sys.transmission_lines_geo:
                tl_group = config_group.create_group("transmission_lines")
                tl_group.attrs["num_lines"] = len(sys.transmission_lines_geo)
                for i, tl in enumerate(sys.transmission_lines_geo):
                    tlg = tl_group.create_group(f"line_{i}")
                    tlg.attrs["line_id"] = tl.line_id or f"line_{i}"
                    tlg.attrs["from_node"] = tl.from_node
                    tlg.attrs["to_node"] = tl.to_node
                    tlg.attrs["capacity_mw"] = tl.capacity_mw or 0.0
                    if tl.waypoints:
                        wp_arr = np.array(
                            [[wp.latitude, wp.longitude] for wp in tl.waypoints],
                            dtype=np.float64,
                        )
                        tlg.create_dataset("waypoints", data=wp_arr)

            # Store fuel route geometry for results visualization: the map
            # draws the fuel flows on it, which only a run with primary
            # energy has. A network can have a route per pair of nodes
            if sys.fuel_transport_routes and self._pe_enabled(sys):
                fr_group = config_group.create_group("fuel_routes")
                fr_group.attrs["num_routes"] = len(sys.fuel_transport_routes)
                for i, rt in enumerate(sys.fuel_transport_routes):
                    rg = fr_group.create_group(f"route_{i}")
                    rg.attrs["route_id"] = rt.get("route_id", f"route_{i}")
                    rg.attrs["from_node"] = rt.get("from_node", 0)
                    rg.attrs["to_node"] = rt.get("to_node", 0)
                    rg.attrs["distance_km"] = rt.get("distance_km", 0.0)
                    wps = rt.get("waypoints", [])
                    if wps:
                        wp_arr = np.array(
                            [[wp.get("latitude", wp.get("lat", 0)),
                              wp.get("longitude", wp.get("lng", 0))]
                             for wp in wps],
                            dtype=np.float64,
                        )
                        rg.create_dataset("waypoints", data=wp_arr)

            # ==============================================================
            # CREATE GROUPS FOR INCREMENTAL DATA
            # ==============================================================
            f.create_group("summary_results")
            f.create_group("detailed_results")
            f.create_group("demand")

            # ==============================================================
            # GLOBAL + INTER-SYSTEM STRUCTURE
            # ==============================================================
            # The ``/systems/{name}/`` group used to mirror per-system
            # detailed_results, summary_results and system_configuration.
            # All three are now derived on read from the root block via
            # ``subsystem_offsets`` / ``subsystem_node_counts`` (see
            # ``results_charts._open_scenario`` and
            # ``_open_system_config``), so the group is no longer
            # written. Subsystem names live in a root attribute below.
            f.attrs["num_systems"] = len(self._system_node_offsets) or 1

            global_grp = f.create_group("global")
            global_grp.create_group("summary_results")
            global_grp.create_group("cost_breakdown")
            global_grp.create_group("demand")

            f.create_group("inter_system").create_group("detailed_results")

        logger.debug(f"Initialized HDF5: {path}")

    @staticmethod
    def _h5safe(name: str) -> str:
        """Sanitize a name for use as an HDF5 dataset name.

        HDF5 interprets ``/`` as a path separator, so names like
        ``"Mainland/Solar PV"`` would create nested groups instead of a
        flat dataset.  Replace ``/`` with `` - ``.
        """
        return name.replace("/", " - ")

    @classmethod
    def _h5_unit_names(cls, names: list[str]) -> list[str]:
        """HDF5 dataset names for a unit list, index-aligned and unique.

        Names are passed through ``_h5safe`` and made unique with
        :func:`unique_unit_names` (a homonym, or ``"A/B"`` next to
        ``"A - B"``, gets a `` (1)``, `` (2)``… suffix).
        """
        return unique_unit_names([cls._h5safe(str(name)) for name in names])

    def _append_year_to_hdf5(self, path: Path, result: YearResults):
        """Append year results to HDF5 file with legacy-compatible structure."""
        import h5py

        num_nodes = self._num_nodes
        hours = result.gen_output.shape[-1] if result.gen_output is not None else 0
        # One dataset name per unit, shared by every per-generator and
        # per-battery group so the same unit has the same name everywhere.
        gen_ds = self._h5_unit_names(self._gen_names)
        bat_ds = self._h5_unit_names(self._bat_names)

        with h5py.File(path, "a") as f:
            # ==============================================================
            # UPDATE SUMMARY RESULTS (expandable datasets)
            # ==============================================================
            summary_group = f["summary_results"]

            summary_data = {
                "year": result.year,
                "threshold": 0,
                "feasible": int(result.feasible),
                "total_cost": result.objective,
                "renewable_penetration": result.re_penetration,
                "co2_emissions": result.emissions,
                "loss_of_load": result.load_shed,
                "n1_security_cost": result.n1_security_cost,
                "transmission_losses": result.transmission_losses,
            }

            for col, value in summary_data.items():
                if col in summary_group:
                    dataset = summary_group[col]
                    old_size = dataset.shape[0]
                    dataset.resize((old_size + 1,))
                    dataset[old_size] = value
                else:
                    summary_group.create_dataset(
                        col, data=[value], maxshape=(None,), chunks=True
                    )

            # ==============================================================
            # STORE DETAILED RESULTS FOR THIS YEAR
            # ==============================================================
            detailed_group = f["detailed_results"]

            scenario_name = f"year_{result.year}_threshold_0"
            if scenario_name in detailed_group:
                del detailed_group[scenario_name]

            scenario = detailed_group.create_group(scenario_name)
            scenario.attrs["year"] = result.year
            scenario.attrs["threshold"] = 0
            scenario.attrs["feasible"] = result.feasible
            scenario.attrs["total_cost"] = result.objective
            scenario.attrs["renewable_penetration"] = result.re_penetration
            scenario.attrs["co2_emissions"] = result.emissions
            scenario.attrs["solve_time"] = result.solve_time
            scenario.attrs["total_generation"] = result.total_generation
            scenario.attrs["total_demand"] = result.total_demand
            scenario.attrs["load_shed"] = result.load_shed
            scenario.attrs["transmission_losses"] = result.transmission_losses
            scenario.attrs["master_re_target"] = result.master_re_target
            # Dispatch windows that failed (1-based; their steps are NaN in
            # the hourly datasets) and the steps the totals above cover
            scenario.attrs["failed_windows"] = np.asarray(result.failed_windows, dtype=np.int64)
            scenario.attrs["dispatched_steps"] = int(result.dispatched_steps)
            scenario.attrs["year_steps"] = int(result.year_steps)
            if result.master_re_target_by_system:
                # A merged run: each system's own target, in the order of
                # the names beside it
                scenario.attrs["master_re_target_systems"] = np.array(
                    list(result.master_re_target_by_system), dtype=h5py.string_dtype())
                scenario.attrs["master_re_target_by_system"] = np.array(
                    list(result.master_re_target_by_system.values()), dtype=float)
            if result.operating_budget is not None:
                scenario.attrs["operating_budget"] = float(result.operating_budget)
            if result.re_growth_cap:
                # Per system, in the order of the names: the renewable
                # generation over demand the cap allowed, that of the year
                # before, what the dispatch reached, and the MWh above it
                caps = result.re_growth_cap
                scenario.attrs["re_growth_cap_systems"] = np.array(
                    list(caps), dtype=h5py.string_dtype())
                for attr, key in (("re_growth_cap", "cap"), ("re_growth_cap_anchor", "anchor"),
                                  ("re_demand_share", "share"), ("re_growth_cap_over", "over")):
                    scenario.attrs[attr] = np.array([c[key] for c in caps.values()], dtype=float)
            # Line losses against those of the flows, and the solves they took
            for prefix, fit in (("master", result.master_line_losses),
                                ("dispatch", result.dispatch_line_losses)):
                for key, val in (fit or {}).items():
                    scenario.attrs[f"{prefix}_line_loss_{key}"] = val

            # --- Generation data (per generator) ---
            if result.gen_output is not None:
                gen_group = scenario.create_group("generation")
                gen_group.attrs["description"] = (
                    "Generation output [nodes x hours] for each generator"
                )
                # Parallel fuel list — same order as self._gen_names,
                # populated by setup / _rebuild_unit_names. Index-safe
                # fallback: empty string if for some reason an entry is
                # missing (shouldn't happen, but the export should never
                # crash on stale state).
                gen_fuels = getattr(self, '_gen_fuels', []) or []
                gen_renewable = getattr(self, '_gen_renewable', []) or []
                gen_in_service = getattr(self, '_gen_in_service_mw', None) or []
                for g, name in enumerate(self._gen_names):
                    if g < result.gen_output.shape[0]:
                        ds_name = gen_ds[g]
                        ds = gen_group.create_dataset(
                            ds_name, data=result.gen_output[g],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["shape"] = f"[{num_nodes} nodes x {hours} hours]"
                        ds.attrs["units"] = "MW"
                        # Declared fuel for this generator — the dashboard
                        # reads this directly to bucket by tech without
                        # parsing the plant's name. Empty string keeps
                        # HDF5 happy when the source data didn't supply
                        # one (e.g. legacy configs).
                        ds.attrs["fuel"] = gen_fuels[g] if g < len(gen_fuels) else ""
                        # The RE share's rule (type "Renewable"), so readers
                        # need not guess it from the fuel or the name
                        if g < len(gen_renewable):
                            ds.attrs["is_renewable"] = bool(gen_renewable[g])
                        _stamp_power_in_service(ds, gen_in_service, g)

            # --- Generator status (unit commitment: units online) ---
            # Only committed generators: a variable renewable has no on/off
            # decision, so no gen_status / gen_startup dataset
            gen_units = getattr(self, '_gen_num_units', None) or []
            committed = getattr(self, '_gen_committed', None) or []

            def _is_committed(g):
                return committed[g] if g < len(committed) else True

            if result.gen_status is not None:
                status_group = scenario.create_group("gen_status")
                status_group.attrs["description"] = (
                    "Generator units online [nodes x hours] for each committed "
                    "generator (0..num_units; 0/1 for a single-unit plant); "
                    "variable renewables have none"
                )
                for g, name in enumerate(self._gen_names):
                    if g < result.gen_status.shape[0] and _is_committed(g):
                        ds_name = gen_ds[g]
                        ds = status_group.create_dataset(
                            ds_name, data=result.gen_status[g],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["shape"] = f"[{num_nodes} nodes x {hours} hours]"
                        ds.attrs["units"] = "units online"
                        _stamp_num_units(ds, gen_units, g)

            # --- Generator startup events (per generator) ---
            if result.gen_startup is not None:
                startup_group = scenario.create_group("gen_startup")
                startup_group.attrs["description"] = (
                    "Generator units started [nodes x hours] for each committed "
                    "generator; each start costs start_up_cost / num_units"
                )
                for g, name in enumerate(self._gen_names):
                    if g < result.gen_startup.shape[0] and _is_committed(g):
                        ds_name = gen_ds[g]
                        ds = startup_group.create_dataset(
                            ds_name, data=result.gen_startup[g],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["shape"] = f"[{num_nodes} nodes x {hours} hours]"
                        ds.attrs["units"] = "units started"
                        _stamp_num_units(ds, gen_units, g)

            # --- Curtailment per node (aggregated across generators) ---
            # Keep the node axis so the visualizer can attribute curtailment
            # to its system via subsystem_offsets when reading.
            if result.curtailment is not None:
                curt = result.curtailment
                if curt.ndim == 3:
                    curt_node = curt.sum(axis=0)        # [gen, node, hour] -> [node, hour]
                elif curt.ndim == 2:
                    curt_node = curt                    # already [node, hour]
                else:
                    curt_node = curt                    # legacy 1D scalar — write as-is
                ds = scenario.create_dataset(
                    "curtailment", data=curt_node,
                    chunks=True, compression="gzip",
                )
                ds.attrs["shape"] = f"[{num_nodes} nodes x {hours} hours]"
                ds.attrs["units"] = "MW"
                ds.attrs["description"] = (
                    "Total renewable curtailment aggregated across all generators"
                )

            # --- Battery charge/discharge (per battery) ---
            for bat_key, bat_data in [
                ("battery_charge", result.bat_charge),
                ("battery_discharge", result.bat_discharge),
            ]:
                if bat_data is not None:
                    bat_group = scenario.create_group(bat_key)
                    bat_group.attrs["description"] = (
                        f"{bat_key} [nodes x hours] for each battery"
                    )
                    bat_in_service = getattr(self, '_bat_in_service_mw', None) or []
                    for b, name in enumerate(self._bat_names):
                        if b < bat_data.shape[0]:
                            ds = bat_group.create_dataset(
                                bat_ds[b], data=bat_data[b],
                                chunks=True, compression="gzip",
                            )
                            ds.attrs["shape"] = f"[{num_nodes} nodes x {hours} hours]"
                            ds.attrs["units"] = "MW"
                            if bat_key == "battery_discharge":
                                _stamp_power_in_service(ds, bat_in_service, b)

            # --- Battery SOC (per battery) ---
            if result.bat_soc is not None:
                soc_group = scenario.create_group("battery_soc")
                soc_group.attrs["description"] = (
                    "Battery state of charge [nodes x hours] for each battery"
                )
                for b, name in enumerate(self._bat_names):
                    if b < result.bat_soc.shape[0]:
                        ds = soc_group.create_dataset(
                            bat_ds[b], data=result.bat_soc[b],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["shape"] = f"[{num_nodes} nodes x {hours} hours]"
                        ds.attrs["units"] = "MWh"

            # --- Reserve data [node x hour] ---
            if result.reserve_static is not None:
                ds = scenario.create_dataset(
                    "reserve_static", data=result.reserve_static,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MW"
                ds.attrs["description"] = "Static reserve provision"

            if result.reserve_dynamic is not None:
                ds = scenario.create_dataset(
                    "reserve_dynamic", data=result.reserve_dynamic,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MW"
                ds.attrs["description"] = "Dynamic reserve provision"

            if result.loss_of_reserve_static is not None:
                ds = scenario.create_dataset(
                    "loss_of_reserve_static", data=result.loss_of_reserve_static,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MW"
                ds.attrs["description"] = "Unmet static reserve requirement"

            if result.loss_of_reserve_dynamic is not None:
                ds = scenario.create_dataset(
                    "loss_of_reserve_dynamic", data=result.loss_of_reserve_dynamic,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MW"
                ds.attrs["description"] = "Unmet dynamic reserve requirement"

            # --- Load shedding [node x hour] ---
            if result.load_shed_array is not None:
                ds = scenario.create_dataset(
                    "loss_load", data=result.load_shed_array,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MW"
                ds.attrs["description"] = "Loss of load (unserved energy)"

            # --- CO2 emissions [node x hour] ---
            if result.co2_emissions is not None:
                ds = scenario.create_dataset(
                    "CO2_emissions", data=result.co2_emissions,
                    chunks=True, compression="gzip",
                )
                # Rate per step, like the MW datasets: tonnes in a step
                # are value × temporal_resolution_hours.
                ds.attrs["units"] = "tCO2/h"
                ds.attrs["description"] = (
                    "CO2 emission rate per node and time step "
                    "(x temporal_resolution_hours = tonnes per step)"
                )

            # --- Voltage angle [node x hour] ---
            if result.voltage_angle is not None:
                ds = scenario.create_dataset(
                    "voltage_angle", data=result.voltage_angle,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "radians"
                ds.attrs["description"] = "Voltage angle at each node"

            # --- Voltage magnitude [bus x hour] (ACOPF only) ---
            if result.voltage_magnitude is not None:
                ds = scenario.create_dataset(
                    "voltage_magnitude", data=result.voltage_magnitude,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "p.u."
                ds.attrs["description"] = "Voltage magnitude (ACOPF formulations only)"

            # --- Reactive generation [gen x bus x hour] (ACOPF only) ---
            if result.reactive_generation is not None:
                ds = scenario.create_dataset(
                    "reactive_generation", data=result.reactive_generation,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MVAr"
                ds.attrs["description"] = "Reactive power dispatch (ACOPF only)"

            # --- AC power flow verification of the DC dispatch ---
            if result.ac_power_flow is not None:
                ac_verification.write(scenario, result.ac_power_flow)

            # --- Demand data ---
            if result.demand is not None:
                # result.demand is [step, node]; store [node, step] like
                # every other per-node dataset, whatever the shape (the
                # orientation used to depend on steps > nodes).
                demand_array = np.array(result.demand, dtype=np.float32)
                demand_data = demand_array.T if demand_array.ndim == 2 else demand_array
                ds = scenario.create_dataset(
                    "demand", data=demand_data,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MW"
                ds.attrs["dimensions"] = "nodes x hours"
                ds.attrs["description"] = "Total system demand"

            # --- Electricity prices ---
            if result.prices is not None:
                # Nodal prices [node x hour]
                # NaN in a step without a price: a failed window, or one
                # whose solve gave no duals
                ds = scenario.create_dataset(
                    "nodal_electricity_prices", data=result.prices,
                    compression="gzip",
                )
                ds.attrs["dimensions"] = "nodes x hours"
                ds.attrs["units"] = "USD/MWh"
                ds.attrs["description"] = "Nodal electricity prices (LMPs)"

                # System-average prices [hour]
                avg_prices = result.prices.mean(axis=0)
                ds = scenario.create_dataset(
                    "electricity_prices", data=avg_prices,
                    compression="gzip",
                )
                ds.attrs["units"] = "USD/MWh"
                ds.attrs["description"] = "System-average electricity prices per timestep"

            # --- Power flow ---
            # The Julia LP keys `power_flow` by (from_bus, to_bus) at the
            # operational bus level, not by master-node pair. Aggregate
            # bus-pair flows up to (from_node, to_node) via bus_to_node;
            # drop intra-node bus lines.
            if result.power_flow and isinstance(result.power_flow, dict):
                flow_array = self._bus_pairs_to_node_flows(result.power_flow, num_nodes)
                max_hours = flow_array.shape[-1]
                if max_hours > 0:
                    ds = scenario.create_dataset(
                        "power_flow", data=flow_array,
                        chunks=True, compression="gzip",
                    )
                    ds.attrs["shape"] = (
                        f"[{num_nodes} from_nodes x {num_nodes} to_nodes x {max_hours} hours]"
                    )
                    ds.attrs["units"] = "MW"
                    ds.attrs["description"] = (
                        "Power flow between nodes (positive = from i to j); "
                        "bus-pair flows aggregated to node-pair via bus_to_node"
                    )

            # --- Line losses [node x hour] ---
            if result.line_losses is not None:
                ds = scenario.create_dataset(
                    "line_losses", data=result.line_losses,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MW"
                ds.attrs["dimensions"] = "nodes x hours"
                ds.attrs["description"] = (
                    "Transmission losses of the DC loss model: half of each "
                    "line's loss at each of its two end nodes"
                )

            # --- Capacity Factor (per generator) ---
            if result.capacity_factor is not None:
                cf_group = scenario.create_group("capacity_factor")
                cf_group.attrs["description"] = "Capacity factor [nodes x hours] for each generator"
                cf_group.attrs["units"] = "dimensionless (0-1)"
                for g, name in enumerate(self._gen_names):
                    if g < result.capacity_factor.shape[0]:
                        ds = cf_group.create_dataset(
                            gen_ds[g], data=result.capacity_factor[g],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["shape"] = f"[{num_nodes} nodes x {hours} hours]"

            # --- Operating cost (per generator) ---
            if result.operating_cost is not None:
                oc_group = scenario.create_group("operating_cost")
                oc_group.attrs["description"] = (
                    "Fuel, O&M and start-ups per MWh produced [nodes x hours] for each "
                    "generator (no investment)")
                oc_group.attrs["units"] = "USD/MWh"
                for g, name in enumerate(self._gen_names):
                    if g < result.operating_cost.shape[0]:
                        ds = oc_group.create_dataset(
                            gen_ds[g], data=result.operating_cost[g],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["shape"] = f"[{num_nodes} nodes x {hours} hours]"

            # --- LCOE of the year (per generator, per battery) ---
            for group_name, values, unit_ds, what in (
                    ("lcoe", result.lcoe, gen_ds,
                     "energy produced: investment annuity of what the master built, "
                     "O&M, fuel and start-ups"),
                    ("battery_lcoe", result.bat_lcoe, bat_ds,
                     "energy discharged: investment annuity of what the master built, "
                     "O&M and the energy bought to charge")):
                if values is None:
                    continue
                lcoe_group = scenario.create_group(group_name)
                lcoe_group.attrs["description"] = (
                    f"Levelized cost of the year's {what} [nodes]; NaN without energy")
                lcoe_group.attrs["units"] = "USD/MWh"
                for ds_name, per_node in zip(unit_ds, values):
                    ds = lcoe_group.create_dataset(ds_name, data=per_node)
                    ds.attrs["shape"] = f"[{num_nodes} nodes]"

            # --- Battery spillage (per battery) ---
            if result.bat_spillage is not None:
                spill_group = scenario.create_group("battery_spillage")
                spill_group.attrs["description"] = "Battery spillage [nodes x hours] for each battery"
                spill_group.attrs["units"] = "MW"
                for b, name in enumerate(self._bat_names):
                    if b < result.bat_spillage.shape[0]:
                        ds = spill_group.create_dataset(
                            bat_ds[b], data=result.bat_spillage[b],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["shape"] = f"[{num_nodes} nodes x {hours} hours]"

            # --- Battery capacity factor (per battery) ---
            if result.bat_capacity_factor is not None:
                bcf_group = scenario.create_group("battery_capacity_factor")
                bcf_group.attrs["description"] = "Battery capacity factor [nodes x hours]"
                bcf_group.attrs["units"] = "dimensionless (0-1)"
                for b, name in enumerate(self._bat_names):
                    if b < result.bat_capacity_factor.shape[0]:
                        ds = bcf_group.create_dataset(
                            bat_ds[b], data=result.bat_capacity_factor[b],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["shape"] = f"[{num_nodes} nodes x {hours} hours]"

            # --- EV variables [node x hour] ---
            if result.ev_charging is not None:
                ds = scenario.create_dataset(
                    "EV_charging", data=result.ev_charging,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MW"
                ds.attrs["description"] = "EV charging demand per node and hour"

            if result.ev_v2g is not None:
                ds = scenario.create_dataset(
                    "EV_V2G", data=result.ev_v2g,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MW"
                ds.attrs["description"] = "Vehicle-to-grid power per node and hour"

            if result.ev_soc is not None:
                ds = scenario.create_dataset(
                    "EV_soc", data=result.ev_soc,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MWh"
                ds.attrs["description"] = "EV fleet state of charge per node and hour"

            if result.ev_loss is not None:
                ds = scenario.create_dataset(
                    "EV_loss", data=result.ev_loss,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MW"
                ds.attrs["description"] = "EV demand not met per node and hour"

            # --- Rooftop solar (behind-the-meter, already netted out of demand) ---
            if result.rooftop_generation is not None:
                ds = scenario.create_dataset(
                    "rooftop_generation", data=result.rooftop_generation,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "MW"
                ds.attrs["description"] = (
                    "Behind-the-meter rooftop solar generation [hour x node]; "
                    "subtracted from gross demand before the LP — diagnostic only"
                )

            # --- Loss of inertia [hour] ---
            if result.loss_of_inertia is not None:
                ds = scenario.create_dataset(
                    "loss_of_inertia", data=result.loss_of_inertia,
                    chunks=True, compression="gzip",
                )
                ds.attrs["units"] = "GW*s"
                ds.attrs["description"] = "System-wide inertia deficit per hour"

            # --- Price decomposition ---
            if result.price_energy_component is not None:
                ds = scenario.create_dataset(
                    "electricity_prices_energy",
                    data=result.price_energy_component,
                    compression="gzip",
                )
                ds.attrs["units"] = "USD/MWh"
                ds.attrs["description"] = "System energy price component (lambda)"

            if result.price_congestion_component is not None:
                ds = scenario.create_dataset(
                    "nodal_electricity_prices_congestion",
                    data=result.price_congestion_component,
                    compression="gzip",
                )
                ds.attrs["dimensions"] = "nodes x hours"
                ds.attrs["units"] = "USD/MWh"
                ds.attrs["description"] = "Congestion price component (mu) per node"

            # --- Technology selling prices ---
            if result.technology_selling_prices:
                tsp_group = scenario.create_group("technology_selling_prices")
                tsp_group.attrs["description"] = "Revenue-weighted price data per technology"
                for tech_name, data in result.technology_selling_prices.items():
                    tech_group = tsp_group.create_group(self._h5safe(tech_name))
                    tech_group.attrs["total_generation"] = data["total_generation"]
                    tech_group.attrs["total_revenue"] = data["total_revenue"]
                    tech_group.attrs["average_selling_price"] = data["average_selling_price"]
                    tech_group.attrs["technology_type"] = data["technology_type"]
                    if data["prices_weights"] is not None and len(data["prices_weights"]) > 0:
                        ds = tech_group.create_dataset(
                            "prices_weights", data=data["prices_weights"],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["columns"] = "price_USD_MWh, generation_MW, timestep"

            # --- Reservoir hydro data (per generator) ---
            if result.reservoir_level is not None:
                res_group = scenario.create_group("reservoir_level")
                res_group.attrs["description"] = (
                    "Reservoir water level at the start of each hour [nodes x hours] per gen")
                for g, name in enumerate(self._gen_names):
                    if g < result.reservoir_level.shape[0]:
                        ds = res_group.create_dataset(
                            gen_ds[g], data=result.reservoir_level[g],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["units"] = "MWh-eq"

            if result.reservoir_spillage is not None:
                spill_group = scenario.create_group("reservoir_spillage")
                spill_group.attrs["description"] = "Reservoir spillage [nodes x hours] per gen"
                for g, name in enumerate(self._gen_names):
                    if g < result.reservoir_spillage.shape[0]:
                        ds = spill_group.create_dataset(
                            gen_ds[g], data=result.reservoir_spillage[g],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["units"] = "MW-eq"

            if result.reservoir_pump is not None:
                pump_group = scenario.create_group("reservoir_pump")
                pump_group.attrs["description"] = "Reservoir pump power [nodes x hours] per gen"
                for g, name in enumerate(self._gen_names):
                    if g < result.reservoir_pump.shape[0]:
                        ds = pump_group.create_dataset(
                            gen_ds[g], data=result.reservoir_pump[g],
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["units"] = "MW"

            # --- Electrolyzers (per electrolyzer, config order) ---
            if result.electrolyzer_power is not None:
                elz_names = self._h5_unit_names(
                    [getattr(e, "name", None) or key for key, e in
                     (self.primary_system.electrolyzers or {}).items()])
                for group_name, data, units, desc in (
                    ("electrolyzer_power", result.electrolyzer_power, "MW",
                     "Electrolyzer power drawn [nodes x hours] per electrolyzer"),
                    ("electrolyzer_h2", result.electrolyzer_h2, "kg/h",
                     "Hydrogen produced [nodes x hours] per electrolyzer"),
                ):
                    if data is None:
                        continue
                    elz_group = scenario.create_group(group_name)
                    elz_group.attrs["description"] = desc
                    for e, name in enumerate(elz_names):
                        if e < data.shape[0]:
                            ds = elz_group.create_dataset(
                                name, data=data[e],
                                chunks=True, compression="gzip",
                            )
                            ds.attrs["units"] = units

            # --- Investments (scalar attrs) ---
            # Keyed by node: a bus-level master's buses are summed per node
            if result.investments:
                for key, val in self._node_investments(result.investments).items():
                    scenario.attrs[f"investment_{key}"] = float(val)

            # --- Retirements (scalar attrs) ---
            if result.retirements:
                for key, value in result.retirements.items():
                    val = float(value) if not isinstance(value, (list, np.ndarray)) else float(np.sum(value))
                    scenario.attrs[f"retirement_{key}"] = val

            # --- Primary Energy ---
            if result.primary_energy:
                pe_grp = scenario.create_group("primary_energy")
                pe = result.primary_energy

                for section in ("total_fuel_supply", "total_ne_demand_satisfied",
                                "total_loss_of_supply", "total_arrival_overflow",
                                "final_storage_levels"):
                    if section in pe and pe[section]:
                        sec_grp = pe_grp.create_group(section)
                        for fuel_name, arr in pe[section].items():
                            sec_grp.create_dataset(
                                fuel_name, data=np.array(arr, dtype=np.float64))

                for cost_key in ("total_fuel_cost", "total_transport_cost", "total_loss_penalty"):
                    if cost_key in pe:
                        pe_grp.attrs[cost_key] = float(pe[cost_key])

                for inv_key in ("transport_investments", "storage_investments"):
                    if inv_key in pe and pe[inv_key]:
                        inv_grp = pe_grp.create_group(inv_key)
                        for fuel_name, arr in pe[inv_key].items():
                            inv_grp.create_dataset(
                                fuel_name, data=np.array(arr, dtype=np.float64))

                # Transport flows: {fuel: [routes × periods]}
                if "transport_flows" in pe and pe["transport_flows"]:
                    tf_grp = pe_grp.create_group("transport_flows")
                    for fuel_name, arr in pe["transport_flows"].items():
                        tf_grp.create_dataset(
                            fuel_name, data=np.array(arr, dtype=np.float64))

                # Fuel burnt by each coupled unit: {unit: [nodes × steps]},
                # under the unit's dataset name of the per-generator groups
                if result.fuel_for_power:
                    ffp_grp = pe_grp.create_group("fuel_for_power")
                    ffp_grp.attrs["units"] = "fuel units per step"
                    ds_of = dict(zip(unique_unit_names(self._gen_names), gen_ds))
                    units = list(result.fuel_for_power)
                    names = unique_unit_names([ds_of.get(str(u)) or self._h5safe(str(u))
                                               for u in units])
                    for unit, name in zip(units, names):
                        ffp_grp.create_dataset(
                            name, data=np.array(result.fuel_for_power[unit], dtype=np.float64),
                            chunks=True, compression="gzip")
            # --- Fuel infrastructure and electrolyzers the master built (#89) ---
            # In service this year, on top of the configured capacity
            fuel_caps = (getattr(self, "_master_fuel_by_year", None) or {}).get(result.year) or {}
            if any(fuel_caps.get(k) for k in ("storage", "transport", "electrolyzer")):
                mf_grp = scenario.create_group("master_fuel_capacity")
                n_routes = len(self.primary_system.fuel_transport_routes or [])
                for kind, size in (("storage", self._num_nodes), ("transport", n_routes)):
                    if not fuel_caps.get(kind):
                        continue
                    kgrp = mf_grp.create_group(kind)
                    fuels = list(fuel_caps[kind])
                    for fuel_name, ds_name in zip(fuels, self._h5_unit_names(fuels)):
                        by_idx = fuel_caps[kind][fuel_name]
                        arr = np.zeros(max([size] + [i + 1 for i in by_idx]))
                        for i, v in by_idx.items():
                            arr[i] = v
                        kgrp.create_dataset(ds_name, data=arr)
                if fuel_caps.get("electrolyzer"):
                    egrp = mf_grp.create_group("electrolyzer")
                    keys = list(fuel_caps["electrolyzer"])
                    for key, ds_name in zip(keys, self._h5_unit_names(keys)):
                        egrp.create_dataset(ds_name, data=np.array(
                            fuel_caps["electrolyzer"][key], dtype=np.float64))

            # --- N-1 Security Results ---
            if (result.n1_gen_reserve_duals is not None
                    or result.n1_binding_contingencies
                    or result.n1_security_cost > 0):
                n1_group = scenario.create_group("n1_security")
                n1_group.attrs["security_cost"] = result.n1_security_cost

                if result.n1_gen_reserve_duals is not None:
                    ds = n1_group.create_dataset(
                        "gen_reserve_duals", data=result.n1_gen_reserve_duals,
                        chunks=True, compression="gzip",
                    )
                    ds.attrs["units"] = "USD/MW"
                    ds.attrs["description"] = "Dual of generation N-1 reserve constraint per hour"

                if result.n1_trans_reserve_duals and isinstance(result.n1_trans_reserve_duals, dict):
                    trans_grp = n1_group.create_group("trans_reserve_duals")
                    trans_grp.attrs["description"] = "Duals of SCOPF transmission contingency constraints"
                    for key, arr in result.n1_trans_reserve_duals.items():
                        key_str = f"line_{key[0]}_outage_{key[1]}_dir_{key[2]}"
                        ds = trans_grp.create_dataset(
                            key_str, data=np.asarray(arr),
                            chunks=True, compression="gzip",
                        )
                        ds.attrs["units"] = "USD/MW"

                if result.n1_binding_contingencies:
                    # Store as variable-length string dataset
                    binding_arr = np.array(result.n1_binding_contingencies, dtype="S")
                    n1_group.create_dataset("binding_contingencies", data=binding_arr)

            # --- Cost Breakdown (granular cost decomposition from optimizer) ---
            if result.cost_breakdown:
                if "cost_breakdown" not in f:
                    f.create_group("cost_breakdown")
                cbd_grp = f["cost_breakdown"]
                year_key = f"year_{result.year}"
                if year_key in cbd_grp:
                    del cbd_grp[year_key]
                yk = cbd_grp.create_group(year_key)
                for cost_name, cost_val in result.cost_breakdown.items():
                    yk.attrs[cost_name] = float(cost_val)

            # ==============================================================
            # STORE DEMAND DATA IN /demand GROUP
            # ==============================================================
            demand_group = f["demand"]

            if result.demand is not None:
                year_demand_name = f"year_{result.year}_base_demand"
                if year_demand_name in demand_group:
                    del demand_group[year_demand_name]

                demand_array = np.array(result.demand, dtype=np.float32)
                ds = demand_group.create_dataset(
                    year_demand_name, data=demand_array,
                    chunks=True, compression="gzip",
                )
                ds.attrs["description"] = (
                    f"Base demand for year {result.year}"
                )
                ds.attrs["units"] = "MW"

            # Update timestamp
            f.attrs["last_update"] = datetime.now().isoformat()

        logger.debug(f"Saved year {result.year} to HDF5 (legacy)")

        # Also write per-system structured data
        self._append_year_per_system(path, result)

    def _append_year_per_system(self, path: Path, result):
        """Write inter-system flow aggregates and global summary into the
        HDF5. Per-system mirrors of detailed_results / summary_results are
        no longer written: they were pure slices of the global block (see
        ``_open_scenario`` in the visualizer)."""
        import h5py

        mapping = self._build_system_unit_mapping()
        if not mapping:
            return

        with h5py.File(path, "a") as f:
            scenario_name = f"year_{result.year}_threshold_0"

            # Per-system detailed_results, summary_results and
            # system_configuration blocks are no longer mirrored: they
            # are derived on read from the root block (see
            # results_charts._open_scenario / _open_system_config).

            # ============================================================
            # INTER-SYSTEM POWER FLOWS
            # ============================================================
            if (result.power_flow and isinstance(result.power_flow, dict)
                    and len(mapping) > 1):
                inter_det = f["inter_system/detailed_results"]
                if scenario_name in inter_det:
                    del inter_det[scenario_name]
                inter_sc = inter_det.create_group(scenario_name)
                inter_sc.attrs["year"] = result.year

                pf_grp = inter_sc.create_group("power_flow")
                max_h = max((len(v) for v in result.power_flow.values()), default=0)

                # Build node→system lookup
                node_to_sys: dict[int, str] = {}
                for sname, smap in mapping.items():
                    for n in range(smap["node_offset"], smap["node_offset"] + smap["node_count"]):
                        node_to_sys[n] = sname

                # Aggregate flows between system pairs. power_flow is keyed
                # by bus pair: map each end to its node, then its system.
                inter_flows: dict[tuple[str, str], np.ndarray] = {}
                for (i, j), flow in result.power_flow.items():
                    nodes = self._bus_pair_nodes(i, j)
                    if nodes is None:
                        continue
                    sys_i = node_to_sys.get(nodes[0])
                    sys_j = node_to_sys.get(nodes[1])
                    if sys_i and sys_j and sys_i != sys_j:
                        pair = (sys_i, sys_j)
                        if pair not in inter_flows:
                            inter_flows[pair] = np.zeros(max_h)
                        inter_flows[pair][:len(flow)] += flow

                for (sa, sb), flow_arr in inter_flows.items():
                    ds_name = f"{sa}_to_{sb}"
                    ds = pf_grp.create_dataset(ds_name, data=flow_arr,
                                               chunks=True, compression="gzip")
                    ds.attrs["units"] = "MW"
                    ds.attrs["description"] = f"Net power flow from {sa} to {sb}"

            # ============================================================
            # GLOBAL SUMMARY & COST BREAKDOWN & DEMAND
            # ============================================================
            global_sum = f["global/summary_results"]
            global_summary_data = {
                "year": result.year,
                "total_cost": result.objective,
                "renewable_penetration": result.re_penetration,
                "co2_emissions": result.emissions,
                "loss_of_load": result.load_shed,
                "total_generation": result.total_generation,
                "total_demand": result.total_demand,
                "transmission_losses": result.transmission_losses,
            }
            for col, value in global_summary_data.items():
                if col in global_sum:
                    dataset = global_sum[col]
                    old_size = dataset.shape[0]
                    dataset.resize((old_size + 1,))
                    dataset[old_size] = value
                else:
                    global_sum.create_dataset(
                        col, data=[value], maxshape=(None,), chunks=True)

            # Global cost breakdown
            if result.cost_breakdown:
                global_cbd = f["global/cost_breakdown"]
                year_key = f"year_{result.year}"
                if year_key in global_cbd:
                    del global_cbd[year_key]
                yk = global_cbd.create_group(year_key)
                for cost_name, cost_val in result.cost_breakdown.items():
                    yk.attrs[cost_name] = float(cost_val)

            # Global demand
            if result.demand is not None:
                global_dem = f["global/demand"]
                dem_key = f"year_{result.year}_base_demand"
                if dem_key in global_dem:
                    del global_dem[dem_key]
                global_dem.create_dataset(
                    dem_key, data=np.array(result.demand, dtype=np.float32),
                    chunks=True, compression="gzip")

        logger.debug(f"Saved year {result.year} per-system data to HDF5")

    def _finalize_hdf5(self, path: Path):
        """Finalize HDF5 output file (matching legacy structure)."""
        import h5py

        with h5py.File(path, "a") as f:
            f.attrs["export_complete"] = True
            f.attrs["export_timestamp"] = datetime.now().isoformat()

        logger.debug(f"Finalized HDF5: {path}")
