"""A demand cell is shared among the nodes whose people live in it.

The density model predicts demand per 0.25° cell (about 27 km). Each cell went
whole to the node nearest to its centre, so nodes closer together than a cell
got no demand and the node that took the cell carried its neighbours'.
"""
from __future__ import annotations

import numpy as np
import pytest

from esfex.models.demand_density_ml import (
    DemandDensityModel,
    _ssp_gdp_total_nearest,
    split_cells_among_anchors,
    split_cells_among_nodes,
)


def _gdp_ssp_available() -> bool:
    try:
        return _ssp_gdp_total_nearest(23.1, -82.4, 2030, "ssp2") is not None
    except Exception:
        return False


def _pixels(pop_at):
    """A cell cut into a 10 x 10 grid whose weights come from *pop_at(lat, lon)*."""
    def fn(lat, lon):
        off = ((np.arange(10) + 0.5) / 10 - 0.5) * 0.25
        la, lo = np.meshgrid(lat + off, lon + off, indexing="ij")
        la, lo = la.ravel(), lo.ravel()
        return la, lo, np.array([pop_at(a, b) for a, b in zip(la, lo)], dtype=float)
    return fn


def test_two_nodes_in_one_cell_share_it_by_population():
    # One cell centred at (18.125, -77.125); a node west of the centre, one east.
    # Three quarters of the people live in the eastern half.
    share, plat, plon, by_area = split_cells_among_nodes(
        [18.125], [-77.125], [18.125, 18.125], [-77.20, -77.05],
        pixels_fn=_pixels(lambda la, lo: 3.0 if lo > -77.125 else 1.0))
    assert by_area == 0
    assert share.shape == (1, 2)
    assert share[0].sum() == pytest.approx(1.0)
    assert share[0, 0] == pytest.approx(0.25)       # the node nearest to the centre no longer takes it all
    assert share[0, 1] == pytest.approx(0.75)
    assert plon[0, 0] < -77.125 < plon[0, 1]        # each part sits on its own side


def test_a_node_far_from_every_person_gets_nothing():
    share, plat, plon, _ = split_cells_among_nodes(
        [18.125], [-77.125], [18.125, 30.0], [-77.125, -60.0],
        pixels_fn=_pixels(lambda la, lo: 1.0))
    assert share[0, 0] == pytest.approx(1.0) and share[0, 1] == 0.0
    assert np.isnan(plat[0, 1])


def test_a_cell_without_population_pixels_is_split_by_area():
    share, _, _, by_area = split_cells_among_nodes(
        [18.125], [-77.125], [18.125, 18.125], [-77.20, -77.05],
        pixels_fn=lambda lat, lon: None)
    assert by_area == 1
    assert share[0] == pytest.approx([0.5, 0.5])    # the boundary between the nodes is the cell's middle


def test_people_outside_the_region_do_not_count():
    # The region is the cell's western half: the eastern node takes only the
    # western pixels that are nearer to it than to the western node.
    region = [(18.0, -77.25), (18.25, -77.25), (18.25, -77.125), (18.0, -77.125)]
    inside, _, _, _ = split_cells_among_nodes(
        [18.125], [-77.125], [18.125, 18.125], [-77.20, -77.05],
        polygon_latlon=region, pixels_fn=_pixels(lambda la, lo: 100.0 if lo > -77.125 else 1.0))
    whole, _, _, _ = split_cells_among_nodes(
        [18.125], [-77.125], [18.125, 18.125], [-77.20, -77.05],
        pixels_fn=_pixels(lambda la, lo: 100.0 if lo > -77.125 else 1.0))
    assert whole[0, 1] > 0.98                       # the crowded east dominates without the region
    assert inside[0, 0] == pytest.approx(1.0)       # with it, only the west counts


def test_small_shares_are_dropped_and_the_row_still_sums_to_one():
    share, _, _, _ = split_cells_among_nodes(
        [18.125], [-77.125], [18.125, 18.125], [-77.20, -77.05],
        pixels_fn=_pixels(lambda la, lo: 1000.0 if lo < -77.125 else 0.001))
    assert share[0, 1] == 0.0 and share[0, 0] == pytest.approx(1.0)


@pytest.mark.skipif(not _gdp_ssp_available() or not DemandDensityModel.is_available(),
                    reason="density model or SSP GDP rasters not present")
def test_forecast_gives_demand_to_two_nodes_of_the_same_cell():
    from esfex.visualization.workflows.demand_estimation_analysis import (
        DemandEstimationConfig,
        DemandProfileBuilder,
        MacroData,
        MeteoData,
        ProxyData,
    )
    # Two nodes 14 km apart in one city and one far to the east: the first two
    # fall in the same cell.
    cfg = DemandEstimationConfig(base_year=2025, simulation_years=1, num_nodes=3,
                                 national_demand_gwh=0.0, ssp_scenario="ssp2")
    proxy = ProxyData(node_lats=[23.023, 23.098, 20.3], node_lons=[-82.258, -82.366, -77.0],
                      node_names=["City west", "City east", "East"], bounds=(19.8, -85.0, 23.3, -74.0))
    macro = MacroData(country_iso="CU", gdp_per_capita=9500.0, population=11_000_000.0,
                      electric_consumption_kwh_capita=1300.0, electricity_access_pct=100.0,
                      urbanization_pct=77.0, pop_growth_by_year={2025: 0.0})
    res = DemandProfileBuilder(cfg).build(proxy, macro, MeteoData(temperature_hourly=list(np.full(8760, 27.0))))
    gwh = np.asarray(res.annual_gwh)
    assert np.all(gwh > 0)                          # the first node used to get 0
    # The parts handed to the bus distribution name their node and add up to it.
    assert len(res.cell_nodes) == len(res.cell_annual_mwh) == len(res.cell_lats)
    for nd in range(3):
        part = sum(m for m, n in zip(res.cell_annual_mwh, res.cell_nodes) if n == nd) / 1000.0
        assert part == pytest.approx(gwh[nd], rel=1e-3)


def test_people_go_to_the_nearest_delivery_point():
    """The order of PyPSA: demand goes to the substation it is nearest to,
    and a node takes what its substations take, wherever its centre is."""
    # One cell; node 0 has its centre in the west and a substation in the east
    # too, node 1 has one substation in the middle. Uniform population.
    cell = ([18.125], [-77.125])
    anchors = ([18.125, 18.125, 18.125], [-77.225, -77.125, -77.025], [0, 1, 0])
    share, plat, plon, _ = split_cells_among_anchors(
        *cell, *anchors, 2, pixels_fn=_pixels(lambda la, lo: 1.0))
    assert share[0].sum() == pytest.approx(1.0)
    node = np.bincount(anchors[2], weights=share[0], minlength=2)
    # Node 0 takes both ends of the cell, node 1 the strip around its substation
    assert node[0] == pytest.approx(0.6) and node[1] == pytest.approx(0.4)
    # Each part sits at the centre of its people: west, middle, east
    assert plon[0, 0] < plon[0, 1] < plon[0, 2]
    # By node centres alone (west and middle) node 1 would take the east too
    by_centre, _, _, _ = split_cells_among_nodes(
        *cell, [18.125, 18.125], [-77.225, -77.125],
        pixels_fn=_pixels(lambda la, lo: 1.0))
    assert by_centre[0, 1] == pytest.approx(0.7)


def test_a_node_without_a_delivery_point_takes_no_share():
    # Three nodes in one cell; the middle one has no bus, so no delivery point.
    # Its people go to the nearest substation instead of staying with a node
    # that cannot serve them.
    cell = ([18.125], [-77.125])
    every, _, _, _ = split_cells_among_nodes(
        *cell, [18.125, 18.125, 18.125], [-77.20, -77.125, -77.05],
        pixels_fn=_pixels(lambda la, lo: 1.0))
    assert every[0, 1] > 0.2
    share, _, _, _ = split_cells_among_anchors(
        *cell, [18.125, 18.125], [-77.20, -77.05], [0, 2], 3,
        pixels_fn=_pixels(lambda la, lo: 1.0))
    node = np.bincount([0, 2], weights=share[0], minlength=3)
    assert node[1] == 0.0
    assert node[0] == pytest.approx(0.5) and node[2] == pytest.approx(0.5)


def test_a_node_with_a_sliver_of_a_cell_is_dropped_with_all_its_points():
    # The two points of node 1 take 0.2 % of the cell each: the node is below
    # the threshold (0.5 %) and leaves the cell
    few = _pixels(lambda la, lo: 1.0 if lo < -77.1 else 0.006)
    share, _, _, _ = split_cells_among_anchors(
        [18.125], [-77.125], [18.2, 18.05, 18.2, 18.05],
        [-77.2, -77.2, -77.0, -77.0], [0, 0, 1, 1], 2, pixels_fn=few)
    assert share[0, 2] == 0.0 and share[0, 3] == 0.0
    assert share[0, :2].sum() == pytest.approx(1.0)
    # With the threshold off each takes its 0.2 %
    raw, _, _, _ = split_cells_among_anchors(
        [18.125], [-77.125], [18.2, 18.05, 18.2, 18.05],
        [-77.2, -77.2, -77.0, -77.0], [0, 0, 1, 1], 2, pixels_fn=few,
        min_share=0.0)
    assert raw[0, 2] == pytest.approx(0.002, abs=2e-4)
