"""Planned maintenance of a system's thermal units, scheduled by margin.

The synthetic availability profile of a thermal unit
(:func:`~esfex.plugins.availability_generator.synthetic_cf.compute_thermal_cf`)
holds its availability outside maintenance only. Its planned maintenance is
a recurring outage window of the system's interruptions calendar
(``outage_schedule``), placed here for the whole fleet at once: largest
first, each outage goes to the days where demand plus the capacity already
out is lowest, so the fleet's outages spread over the low-demand part of the
year instead of falling together. A plant with several units
(``num_units``) is maintained one unit at a time, at availability
``(n - 1) / n``, and its units' windows do not overlap while the year has
room for them.

Pure Python on the Studio's system state (``GuiSystemState``), so a script
can schedule a system headless.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from esfex.plugins.availability_generator.synthetic_cf import (
    _THERMAL_DEFAULTS,
    thermal_outage_split,
)

_HOURS = 8760
_DAYS = _HOURS // 24


@dataclass
class MaintenanceResult:
    """What :func:`schedule_state_maintenance` placed."""

    windows: list[dict]      # outage windows, in the calendar's dict shape
    units: int               # plants (generator instances) scheduled
    peak_out_mw: float       # largest capacity out at one hour
    thermal_mw: float        # thermal capacity of the plants scheduled


def _system_demand(state) -> np.ndarray:
    """Hourly demand of the first model year, summed over the nodes."""
    total = np.zeros(_HOURS)
    found = False
    for node in getattr(state, "nodes", None) or []:
        data = getattr(getattr(node, "demand", None), "data", None)
        if data is not None and len(data) >= _HOURS:
            total += np.asarray(data[:_HOURS], dtype=float)
            found = True
    if not found:
        raise ValueError("the system has no hourly demand")
    return total


def schedule_outages(demand: np.ndarray, items: list[tuple[str, float, int]]
                     ) -> list[tuple[str, int, int]]:
    """Place each outage ``(plant, MW, hours)`` where the margin is largest.

    Largest MW first, each outage starts at the day (of a circular year)
    whose span has the lowest peak of demand plus the MW already out; ties
    go to the lower mean, then the earlier day. Outages of the same plant
    do not overlap while another start is free. Returns ``(plant,
    start_hour, end_hour)`` per item, ``end_hour`` past 8760 when the
    outage runs into January.
    """
    out = np.zeros(_HOURS)
    busy: dict[str, np.ndarray] = {}
    placed = []
    order = sorted(range(len(items)), key=lambda i: (-items[i][1], items[i][0], i))
    for i in order:
        plant, mw, hours = items[i]
        days = max(1, min(_DAYS, round(hours / 24)))
        daily = (demand + out).reshape(_DAYS, 24)
        peak, mean = daily.max(axis=1), daily.mean(axis=1)
        span = (np.arange(_DAYS)[:, None] + np.arange(days)[None, :]) % _DAYS
        score_peak, score_mean = peak[span].max(axis=1), mean[span].mean(axis=1)
        taken = busy.setdefault(plant, np.zeros(_DAYS, dtype=bool))
        clash = taken[span].any(axis=1)
        ok = ~clash if (~clash).any() else np.ones(_DAYS, dtype=bool)
        cand = np.flatnonzero(ok)
        best = cand[np.lexsort((cand, score_mean[cand], score_peak[cand]))[0]]
        hrs = (best * 24 + np.arange(days * 24)) % _HOURS
        out[hrs] += mw
        taken[span[best]] = True
        placed.append((i, plant, int(best * 24), int(best * 24 + days * 24)))
    placed.sort()
    return [(p, s, e) for _, p, s, e in placed]


def schedule_state_maintenance(state, label: str = "") -> MaintenanceResult:
    """Recurring maintenance windows for the thermal units of ``state``.

    A unit is thermal when its fuel is one of the synthetic thermal
    families (gas, coal, diesel, fuel oil, nuclear, geothermal, biomass,
    biogas, waste). Each gets its family's maintenance weeks, shortened
    when its mean availability does not leave room for them
    (:func:`thermal_outage_split`). Raises ``ValueError`` when the system
    has no hourly demand: the schedule follows the demand.
    """
    from esfex.visualization.workflows.grid_mapping_builder import _normalize_fuel_key

    demand = _system_demand(state)
    items: list[tuple[str, float, int]] = []
    shares: dict[str, float] = {}
    thermal_mw = 0.0
    for iid, gen in (getattr(state, "generators", None) or {}).items():
        fuel = _normalize_fuel_key(getattr(gen, "fuel", "") or "")
        mw = float(getattr(gen, "rated_power", 0.0) or 0.0)
        if fuel not in _THERMAL_DEFAULTS or mw <= 0:
            continue
        _, weeks = thermal_outage_split(fuel)
        hours = round(weeks * 168)
        if hours <= 0:
            continue
        n = max(1, int(getattr(gen, "num_units", 1) or 1))
        thermal_mw += mw
        shares[iid] = 1.0 - 1.0 / n
        items.extend((iid, mw / n, hours) for _ in range(n))

    windows, out = [], np.zeros(_HOURS)
    for iid, start, end in schedule_outages(demand, items):
        windows.append({
            "element_type": "generator", "element_id": iid,
            "start_hour": start, "end_hour": end,
            "availability": shares[iid], "label": label,
            "recurring": True, "node": None,
        })
        mw = state.generators[iid].rated_power * (1.0 - shares[iid])
        out[np.arange(start, end) % _HOURS] += mw
    return MaintenanceResult(windows=windows, units=len(shares),
                             peak_out_mw=float(out.max()), thermal_mw=thermal_mw)
