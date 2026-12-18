"""Cross-source generator merge: another source's plant is dropped where an
OSM plant already lists it (finding 2 of the Caribbean case: plants whose
sources disagree on the fuel were kept twice)."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from esfex.visualization.workflows.grid_mapping_fetchers import (  # noqa: E402
    GridFeature,
    _generator_gap_fill,
)

# 1 m of latitude ~ 1/111000 degree
M = 1 / 111_000


def _gen(source, name, fuel, mw, dlat_m=0.0):
    return GridFeature(source=source, feature_type="generator", name=name,
                       latitude=18.0 + dlat_m * M, longitude=-66.0,
                       capacity_mw=mw, fuel=fuel)


def _names(kept):
    return sorted(g.name for g in kept)


def test_a_fossil_plant_listed_under_another_fuel_close_by_is_one_plant():
    # Costa Sur: OSM 990 MW fuel oil, GEM's units as natural gas 100 m away
    osm = _gen("osm", "Costa Sur", "Fuel Oil", 990.0)
    gem = [_gen("gem", f"Costa Sur unit {i}", "Natural Gas", mw, 100.0)
           for i, mw in enumerate((85.0, 85.0, 410.0, 410.0))]
    assert _names(_generator_gap_fill([osm, *gem], 2.0)) == ["Costa Sur"]


def test_distinct_fossil_plants_of_other_fuels_stay():
    # Sultana del Este (gas barge) 529 m from San Pedro Vapor (oil)
    osm = _gen("osm", "San Pedro Vapor", "Diesel", 33.0)
    gem = _gen("gem", "Sultana del Este", "Natural Gas", 153.9, 529.0)
    assert _names(_generator_gap_fill([osm, gem], 2.0)) == [
        "San Pedro Vapor", "Sultana del Este"]


def test_same_fuel_keeps_its_wider_reach():
    osm = _gen("osm", "Plant", "Natural Gas", 100.0)
    gem = _gen("gem", "Plant (GEM)", "Natural Gas", 100.0, 1500.0)
    assert _names(_generator_gap_fill([osm, gem], 2.0)) == ["Plant"]


def test_a_renewable_next_to_a_fossil_plant_is_another_plant():
    osm = _gen("osm", "Diesel plant", "Diesel", 40.0)
    wri = _gen("wri", "Solar park", "Solar", 20.0, 50.0)
    assert _names(_generator_gap_fill([osm, wri], 2.0)) == ["Diesel plant", "Solar park"]


def test_a_marker_without_capacity_covers_nothing():
    osm = _gen("osm", "Marker", "Fuel Oil", 1.0)
    gem = _gen("gem", "Real plant", "Natural Gas", 120.0, 50.0)
    assert _names(_generator_gap_fill([osm, gem], 2.0)) == ["Marker", "Real plant"]
