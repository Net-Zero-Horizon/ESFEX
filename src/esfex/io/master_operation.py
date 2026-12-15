"""The master problem's operation on the days it models.

The master plans with a few days per year (representative and critical
days, or TSAM periods), each weighted by the days of the year it stands
for. :func:`operation_from_julia` turns the Julia
``extract_master_operation`` result into the layout of the dispatch's
results: per unit and node, ``(nodes, steps)`` arrays with the steps of the
year's days one after another, plus a table of the days. The runner keeps
it in ``master_solution["operation"]`` and writes it to the ``master/``
group of the results file (:func:`write_master_operation`).

Layout (deterministic master)::

    {
        "days": {"year": [...], "start_step": [...], "steps": [...],
                 "weight": [...], "kind": [...], "date": [...]},
        "years": {year: {"generation": {unit: array}, "battery_charge": {...},
                         "battery_discharge": {...}, "battery_soc": {...},
                         "reservoir_level": {...}, "reservoir_spillage": {...},
                         "reservoir_pump": {...}, "curtailment": array,
                         "loss_load": array, "demand": array}},
    }

A stochastic master has ``"scenarios": {name: {"probability": p,
"years": {...}}}`` instead of ``"years"``, and a ``"scenario"`` column in
``"days"``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import numpy as np

# Per-unit groups: (output group, Julia field of the existing units, Julia
# field of the units the master builds)
UNIT_GROUPS = (
    ("generation", "generation", "technology_generation"),
    ("battery_charge", "battery_charge", "battery_technology_charge"),
    ("battery_discharge", "battery_discharge", "battery_technology_discharge"),
    ("battery_soc", "battery_soc", "battery_technology_soc"),
    ("reservoir_level", "reservoir_level", None),
    ("reservoir_spillage", "reservoir_spillage", None),
    ("reservoir_pump", "reservoir_pump", None),
)
# Groups of the generators (the others are of the batteries)
_GENERATOR_GROUPS = {"generation", "reservoir_level", "reservoir_spillage", "reservoir_pump"}
SERIES = ("curtailment", "loss_load", "demand")
UNITS = {
    "generation": "MW", "battery_charge": "MW", "battery_discharge": "MW",
    "battery_soc": "MWh", "reservoir_level": "MWh-eq", "reservoir_spillage": "MW-eq",
    "reservoir_pump": "MW", "curtailment": "MW", "loss_load": "MW", "demand": "MW",
}
DAY_COLUMNS = ("year", "start_step", "steps", "weight", "kind")


def dataset_names(names: list[str]) -> list[str]:
    """Index-aligned dataset names, by the rule of the dispatch's results
    (``Orchestrator._h5_unit_names``): ``/`` becomes `` - `` and homonyms
    get `` (1)``, `` (2)``…"""
    from esfex.runner import unique_unit_names

    return unique_unit_names([str(n).replace("/", " - ") for n in names])


def _array(m: Any) -> np.ndarray:
    return np.array(m, dtype=float)


def operation_from_julia(
    ops: Any,
    generators: list[str],
    technologies: list[str],
    batteries: list[str],
    battery_technologies: list[str],
    years: list[int],
    steps_per_year: int,
    scenarios: Optional[list[tuple[str, float]]] = None,
) -> dict[str, Any]:
    """The operation of ``extract_master_operation`` (``ops``) in the
    layout of the module docstring, without dates (:func:`add_dates`).

    Unit names are the configuration's; a unit the master builds is
    ``"Investment <technology>"``, as in the dispatch's results.
    ``steps_per_year`` turns a day's first master step into its step within
    its year (``start_step``, 0-based). ``scenarios`` are a stochastic
    master's ``(name, probability)``, in its order.
    """
    gen_ds = dataset_names(list(generators) + [f"Investment {t}" for t in technologies])
    bat_ds = dataset_names(list(batteries) + [f"Investment {b}" for b in battery_technologies])
    n_gen, n_bat = len(generators), len(batteries)
    scenarios = list(scenarios or [])
    days: dict[str, list] = {c: [] for c in DAY_COLUMNS}
    if scenarios:
        days["scenario"] = []
    out_years: dict[str, dict] = {}
    for op in ops:
        year = int(op.year)
        y_idx = list(years).index(year) if year in years else 0
        k = int(op.scenario_idx)
        for d in op.days:
            days["year"].append(year)
            days["start_step"].append(int(d.start_hour) - 1 - y_idx * steps_per_year)
            days["steps"].append(int(d.hours))
            days["weight"].append(float(d.weight))
            days["kind"].append(str(d.kind))
            if scenarios:
                days["scenario"].append(scenarios[k - 1][0] if k >= 1 else "")
        entry: dict[str, Any] = {}
        for group, field, built_field in UNIT_GROUPS:
            names, offset = (gen_ds, n_gen) if group in _GENERATOR_GROUPS else (bat_ds, n_bat)
            units: dict[str, np.ndarray] = {}
            for idx, m in getattr(op, field).items():
                units[names[int(idx) - 1]] = _array(m)
            if built_field is not None:
                for idx, m in getattr(op, built_field).items():
                    units[names[offset + int(idx) - 1]] = _array(m)
            entry[group] = units
        for s in SERIES:
            entry[s] = _array(getattr(op, s))
        if scenarios and k >= 1:
            name, prob = scenarios[k - 1]
            sc = out_years.setdefault("scenarios", {}).setdefault(
                name, {"probability": float(prob), "years": {}})
            sc["years"][year] = entry
        else:
            out_years.setdefault("years", {})[year] = entry
    return {"days": days, **out_years}


def add_operation(store: dict[str, Any], op: Optional[dict[str, Any]],
                  keep_years: Optional[list[int]] = None) -> None:
    """Add a master's operation (:func:`operation_from_julia`) to ``store``,
    only its ``keep_years`` when given (a myopic master plans one year)."""
    if not op:
        return
    keep = None if keep_years is None else {int(y) for y in keep_years}
    days = op.get("days", {})
    rows = [i for i, y in enumerate(days.get("year", [])) if keep is None or y in keep]
    sd = store.setdefault("days", {})
    for col, values in days.items():
        sd.setdefault(col, []).extend(values[i] for i in rows)
    for year, entry in op.get("years", {}).items():
        if keep is None or year in keep:
            store.setdefault("years", {})[year] = entry
    for name, sc in op.get("scenarios", {}).items():
        dst = store.setdefault("scenarios", {}).setdefault(
            name, {"probability": sc["probability"], "years": {}})
        for year, entry in sc["years"].items():
            if keep is None or year in keep:
                dst["years"][year] = entry


def add_dates(store: dict[str, Any], data_start: datetime, first_year: int,
              step_hours: int) -> None:
    """Add each day's ``date`` (``YYYY-MM-DD HH:MM``) to ``store["days"]``:
    the data's own date of its first step, year ``y`` being the
    ``y - first_year``-th 8760-h block from ``data_start`` (Feb 29 skipped,
    as everywhere in ESFEX)."""
    from esfex.utils.temporal import HOURS_STD_YEAR, model_time_index

    days = store.get("days")
    if not days or not days.get("year"):
        return
    step_hours = max(1, int(step_hours))
    per_year = HOURS_STD_YEAR // step_hours
    steps = [(int(y) - int(first_year)) * per_year + int(s)
             for y, s in zip(days["year"], days["start_step"])]
    idx = model_time_index(data_start, max(steps) + 1, step_hours)
    days["date"] = [idx[s].strftime("%Y-%m-%d %H:%M") if s >= 0 else "" for s in steps]


def write_master_operation(path: Optional[Path], store: dict[str, Any],
                           step_hours: int) -> None:
    """Write ``store`` to the ``master/`` group of the results file at
    ``path``: ``master/days/`` (one dataset per column), ``master/year_YYYY/``
    per year (a stochastic master: ``master/scenario_<name>/year_YYYY/``),
    each with the dispatch's per-unit groups and the ``curtailment``,
    ``loss_load`` and ``demand`` datasets, ``(nodes, steps)``,
    gzip-compressed. The years of ``store`` replace the same years of an
    existing group; its other years are kept (a resumed myopic run solves
    the masters of the years left)."""
    if path is None or not store or not store.get("days", {}).get("year"):
        return
    import h5py

    new_years = {int(y) for y in store["days"]["year"]}
    days = {c: list(v) for c, v in store["days"].items()}

    def write_year(grp, entry):
        for group, _, _ in UNIT_GROUPS:
            units = entry.get(group) or {}
            if not units:
                continue
            g = grp.create_group(group)
            for name, arr in units.items():
                ds = g.create_dataset(name, data=arr, chunks=True, compression="gzip")
                ds.attrs["units"] = UNITS[group]
                ds.attrs["dimensions"] = "nodes x steps"
        for s in SERIES:
            ds = grp.create_dataset(s, data=entry[s], chunks=True, compression="gzip")
            ds.attrs["units"] = UNITS[s]
            ds.attrs["dimensions"] = "nodes x steps"

    with h5py.File(path, "a") as f:
        if "master" in f:
            old = f["master"]
            if "days" in old and "year" in old["days"]:
                years = old["days/year"][...].tolist()
                keep = [i for i, y in enumerate(years) if int(y) not in new_years]
                cols = {c: old["days"][c][...].tolist() for c in old["days"]}
                for c in days:
                    prev = [cols[c][i] for i in keep] if c in cols else [""] * len(keep)
                    prev = [v.decode() if isinstance(v, bytes) else v for v in prev]
                    days[c] = prev + days[c]
            for y in new_years:
                if f"year_{y}" in old:
                    del old[f"year_{y}"]
                for name in list(old):
                    if name.startswith("scenario_") and f"year_{y}" in old[name]:
                        del old[name][f"year_{y}"]
            del old["days"]
            root = old
        else:
            root = f.create_group("master")
        root.attrs["temporal_resolution_hours"] = int(step_hours)
        root.attrs["description"] = (
            "Operation of the master problem on the days it models, per unit and "
            "node; the steps of a year's days one after another, in the order of "
            "master/days")
        dg = root.create_group("days")
        for col, values in days.items():
            if col in ("kind", "date", "scenario"):
                dg.create_dataset(col, data=np.array([str(v) for v in values], dtype="S"))
            elif col == "weight":
                dg.create_dataset(col, data=np.array(values, dtype=float))
            else:
                dg.create_dataset(col, data=np.array(values, dtype=int))
        for year, entry in sorted(store.get("years", {}).items()):
            write_year(root.create_group(f"year_{year}"), entry)
        for name, sc in store.get("scenarios", {}).items():
            sg = root.require_group(f"scenario_{name.replace('/', ' - ')}")
            sg.attrs["probability"] = float(sc["probability"])
            for year, entry in sorted(sc["years"].items()):
                write_year(sg.create_group(f"year_{year}"), entry)
