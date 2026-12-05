"""Planned maintenance of thermal units: a flat profile outside maintenance,
and recurring calendar windows placed for the whole fleet by margin
(finding 29 of the Caribbean case study: the old profiles took 33-58 % of a
fleet out in the same weeks)."""

from __future__ import annotations

import os
from types import SimpleNamespace

import numpy as np
import pytest

from esfex.plugins.availability_generator.maintenance import (
    schedule_outages,
    schedule_state_maintenance,
)
from esfex.plugins.availability_generator.synthetic_cf import (
    compute_thermal_cf,
    thermal_outage_split,
)

H = 8760


def _out_mw(windows, items_mw):
    out = np.zeros(H)
    for (plant, start, end), mw in zip(windows, items_mw):
        out[np.arange(start, end) % H] += mw
    return out


@pytest.mark.parametrize("fuel", ["naturalgas", "coal", "diesel", "fuel_oil", "nuclear"])
def test_profile_and_maintenance_give_the_requested_mean(fuel):
    avail, weeks = thermal_outage_split(fuel)
    cf = compute_thermal_cf(fuel)
    assert np.all(cf == cf[0]) and cf[0] == pytest.approx(avail)  # flat
    # Outside maintenance avail, inside 0: the year mean is the family's
    out = round(weeks * 168)
    mean = avail * (H - out) / H
    from esfex.plugins.availability_generator.synthetic_cf import _THERMAL_DEFAULTS
    assert mean == pytest.approx(_THERMAL_DEFAULTS[fuel]["annual_cf"], abs=1e-3)


def test_a_mean_without_room_for_the_weeks_shortens_the_maintenance():
    # 0.95 leaves 0.05 of the year: 2.6 weeks, not the 4 asked for
    avail, weeks = thermal_outage_split("fuel_oil", annual_cf=0.95, maint_weeks=4)
    assert avail == 1.0
    assert weeks == pytest.approx(0.05 * H / 168)
    # The old profile clipped silently: 0.923 instead of 0.95
    assert compute_thermal_cf("fuel_oil", annual_cf=0.95, maint_weeks=4).mean() == 1.0


def test_outages_go_where_demand_leaves_the_most_margin():
    # Demand high from June to October: maintenance stays out of it
    demand = np.full(H, 100.0)
    demand[150 * 24:300 * 24] = 300.0
    items = [(f"g{i}", 50.0, 3 * 168) for i in range(6)]
    placed = schedule_outages(demand, items)
    out = _out_mw(placed, [50.0] * 6)
    assert out[150 * 24:300 * 24].max() == 0.0


def test_a_fleet_is_not_taken_out_together():
    # Flat demand: four 100 MW plants, 4 weeks each, fit one after another
    items = [(f"g{i}", 100.0, 4 * 168) for i in range(4)]
    out = _out_mw(schedule_outages(np.full(H, 50.0), items), [100.0] * 4)
    assert out.max() == 100.0


def test_largest_units_choose_first_and_units_of_a_plant_do_not_overlap():
    demand = np.full(H, 100.0)
    items = [("small", 10.0, 2 * 168), ("plant", 60.0, 3 * 168), ("plant", 60.0, 3 * 168)]
    placed = schedule_outages(demand, items)
    assert [p for p, _, _ in placed] == ["small", "plant", "plant"]  # input order
    (_, s1, e1), (_, s2, e2) = placed[1], placed[2]
    assert e1 <= s2 or e2 <= s1 or (s1 - e2) % H == 0


def _state(gens, demand=True):
    nodes = [SimpleNamespace(demand=SimpleNamespace(
        data=list(np.full(2 * H, 80.0)) if demand else None))]
    return SimpleNamespace(nodes=nodes, generators={
        iid: SimpleNamespace(fuel=f, rated_power=mw, num_units=n)
        for iid, (f, mw, n) in gens.items()})


def test_state_schedule_unit_by_unit_with_recurring_windows():
    st = _state({"cc_n0": ("Natural Gas", 300.0, 3), "pv_n0": ("Sun", 50.0, 1),
                 "eng_n1": ("Diesel", 20.0, 1)})
    res = schedule_state_maintenance(st, label="m")
    by = {}
    for w in res.windows:
        by.setdefault(w["element_id"], []).append(w)
    assert set(by) == {"cc_n0", "eng_n1"}          # solar has no maintenance
    assert len(by["cc_n0"]) == 3                    # one window per unit
    assert all(w["availability"] == pytest.approx(2 / 3) for w in by["cc_n0"])
    assert by["eng_n1"][0]["availability"] == 0.0
    assert all(w["recurring"] and w["label"] == "m" for w in res.windows)
    assert res.units == 2 and res.thermal_mw == 320.0
    assert res.peak_out_mw == pytest.approx(100.0)   # one 100 MW unit at a time


def test_no_demand_is_an_error():
    with pytest.raises(ValueError):
        schedule_state_maintenance(_state({"g": ("Coal", 100.0, 1)}, demand=False))


def test_a_new_schedule_replaces_the_maintenance_and_keeps_the_user_windows():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6.QtWebEngineWidgets")
    from esfex.visualization.panels.interruptions_dialog import (
        maintenance_labels, schedule_with_maintenance,
    )

    labels = maintenance_labels()
    assert {"Planned maintenance", "Mantenimiento planificado"} <= labels
    st = _state({"g_n0": ("Coal", 100.0, 1)})
    mine = {"element_type": "generator", "element_id": "g_n0", "start_hour": 10,
            "end_hour": 20, "availability": 0.5, "label": "repair", "recurring": False,
            "node": None}
    old = dict(mine, label="Mantenimiento planificado", start_hour=500, end_hour=900)
    line = dict(mine, element_type="line", element_id="L1", label="Planned maintenance")
    schedule, res = schedule_with_maintenance(st, [mine, old, line])
    assert mine in schedule and line in schedule and old not in schedule
    assert len(schedule) == 2 + len(res.windows) == 3
