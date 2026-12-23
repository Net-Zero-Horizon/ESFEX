"""The AC power flow verification of a year's dispatch in the results file.

The verification solves the AC power flow of the steps of each dispatch window
that ``ac_power_flow.check_hours`` selects. Its per-step results keep the
year's time axis: NaN in a step that was not checked or whose window failed,
and in all but ``converged`` and ``max_mismatch`` in a step whose power flow
did not converge.
"""

from __future__ import annotations

import h5py
import numpy as np

# {series: (axis before the steps, units, description)}
SERIES = {
    "converged": (None, None, "1: the AC power flow converged; 0: it did not"),
    "max_mismatch": (None, "p.u.", "Largest bus power mismatch at the last iteration"),
    "losses": (None, "MW", "Active power losses of the network"),
    "voltage_violations": (None, None, "Buses outside the voltage limits"),
    "branch_overloads": (None, None, "Branches above their rating"),
    "voltage_magnitude": ("bus", "p.u.", "Bus voltage magnitude"),
    "voltage_angle": ("bus", "radians", "Bus voltage angle"),
    "branch_flow": ("branch", "MVA", "Apparent power of each branch, the larger of its two ends"),
}


def empty_series(steps: int, buses: int, branches: int) -> dict:
    """The per-step results over *steps* steps, all NaN."""
    size = {None: (), "bus": (buses,), "branch": (branches,)}
    return {name: np.full(size[axis] + (steps,), np.nan)
            for name, (axis, _, _) in SERIES.items()}


def join_windows(windows: list) -> dict | None:
    """The year's verification from its windows' ones, in order: a list of
    ``(verification, committed steps)``, None for a window without one (it
    failed to solve). None when no window has one."""
    first = next((w for w, _ in windows if w is not None), None)
    if first is None:
        return None
    blocks = [w["series"] if w is not None else
              empty_series(steps, len(first["bus_id"]), len(first["branch_id"]))
              for w, steps in windows]
    out = dict(first)
    out["series"] = {name: np.concatenate([b[name] for b in blocks], axis=-1)
                     for name in SERIES}
    return out


def totals(ver: dict) -> dict:
    """The verification in figures: steps checked, converged, and with a
    violation; extreme voltages and highest loading (flow over rating) of the
    branches it checks. The extremes are left out when no step converged."""
    s = ver["series"]
    out = {
        "steps_checked": int(np.isfinite(s["converged"]).sum()),
        "steps_converged": int(np.nansum(s["converged"])),
        "steps_with_voltage_violations": int((s["voltage_violations"] > 0).sum()),
        "steps_with_overloads": int((s["branch_overloads"] > 0).sum()),
    }
    if np.isfinite(s["voltage_magnitude"]).any():
        out["lowest_voltage"] = float(np.nanmin(s["voltage_magnitude"]))
        out["highest_voltage"] = float(np.nanmax(s["voltage_magnitude"]))
    rating = np.asarray(ver["branch_rating"], dtype=float)
    # A DC line carries what the dispatch set within its rating
    limited = (rating > 0) & (np.asarray(ver["branch_type"]) != "dc_line")
    loading = s["branch_flow"][limited] / rating[limited, None]
    if np.isfinite(loading).any():
        out["highest_loading"] = float(np.nanmax(loading))
    return out


def write(scenario: h5py.Group, ver: dict) -> None:
    """Write the year's verification as the group ``ac_power_flow``."""
    grp = scenario.create_group("ac_power_flow")
    grp.attrs["description"] = "AC power flow verification of the DC dispatch"
    grp.attrs["voltage_min_pu"] = ver["voltage_min_pu"]
    grp.attrs["voltage_max_pu"] = ver["voltage_max_pu"]
    for key, value in totals(ver).items():
        grp.attrs[key] = value
    text = h5py.string_dtype()
    for key in ("bus_id", "branch_id", "branch_type"):
        grp.create_dataset(key, data=np.array(ver[key], dtype=object), dtype=text)
    for key in ("branch_from_bus", "branch_to_bus"):
        grp.create_dataset(key, data=np.asarray(ver[key], dtype=np.int64))
    ds = grp.create_dataset("branch_rating", data=np.asarray(ver["branch_rating"], dtype=float))
    ds.attrs["units"] = "MVA"
    for name, (axis, units, description) in SERIES.items():
        ds = grp.create_dataset(name, data=ver["series"][name], chunks=True, compression="gzip")
        ds.attrs["dimensions"] = "hours" if axis is None else f"{axis} x hours"
        ds.attrs["description"] = description
        if units:
            ds.attrs["units"] = units
