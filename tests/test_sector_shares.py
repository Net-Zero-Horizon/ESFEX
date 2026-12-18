"""A run holds each sector's share of the demand at each node, not a series.

The shares are fixed in time, so a sector's demand is the demand times its
share. The run held hours x nodes per sector for the whole horizon (about
1 GB for 136 nodes, 26 years and 4 sectors), made by a loop over every hour
and node; each window now takes its sectors' demand from its own net demand.
"""

import sys
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _create_orchestrator, _make_esfex_config, _make_system_config  # noqa: E402

from esfex.config.schema import DemandSectorConfig  # noqa: E402
from esfex.io.demand import create_sectoral_demand, sector_shares  # noqa: E402
from esfex.runner import SimulationState  # noqa: E402

# Node 0's proportions add up to 1; node 1's to 0.8 (normalized)
DISTRIBUTION = {0: {"homes": 0.6, "industry": 0.4}, 1: {"homes": 0.2, "industry": 0.6}}


def _orchestrator(tmp_path):
    sysc = _make_system_config().model_copy(update={
        "sector_distribution": DISTRIBUTION,
        "electric_demand": {"homes": DemandSectorConfig(),
                            "industry": DemandSectorConfig(criticality="high")}})
    return _create_orchestrator(config=_make_esfex_config(sysc), tmp_path=tmp_path)


def test_the_shares_of_a_node_add_up_to_one():
    shares = sector_shares(DISTRIBUTION, ["homes", "industry"], 3)
    np.testing.assert_allclose(shares["homes"], [0.6, 0.25, 0.6])
    np.testing.assert_allclose(shares["industry"], [0.4, 0.75, 0.4])   # node 2: node 0's
    # A node without a positive proportion splits equally
    assert sector_shares({0: {"homes": 0.0}}, ["homes", "industry"], 1)["homes"].tolist() == [0.5]
    # The demand of every sector is the demand times its share
    demand = np.arange(6.0).reshape(2, 3)
    split = create_sectoral_demand(demand, DISTRIBUTION)
    np.testing.assert_allclose(split["homes"] + split["industry"], demand)
    np.testing.assert_allclose(split["industry"], demand * [0.4, 0.75, 0.4])


def test_the_run_holds_one_share_per_node_and_sector(tmp_path):
    orch = _orchestrator(tmp_path)
    orch._sector_shares = shares = orch._create_sector_shares(3)
    assert {k: v.shape for k, v in shares.items()} == {"homes": (3,), "industry": (3,)}
    np.testing.assert_allclose(orch._sectoral_of(np.ones((4, 3)))["industry"],
                               [[0.4, 0.75, 0.4]] * 4)


def test_each_window_takes_its_sectors_from_its_net_demand(tmp_path):
    """Two windows, rooftop generation taken off the demand: the sectors'
    demand is the values the run's series gave, scaled as the demand was."""
    orch = _orchestrator(tmp_path)
    orch.config.temporal.use_rolling_horizon = True
    orch.config.temporal.rolling_horizon_hours = 48
    orch.config.temporal.overlap_hours = 24
    orch.state = SimulationState(year=2025, base_year=2025, units_config={})
    orch._sector_shares = orch._create_sector_shares(2)
    orch._total_hours = 96
    rng = np.random.default_rng(1)
    demand = rng.uniform(10.0, 50.0, (96, 2))
    orch._rooftop_generation = rng.uniform(0.0, 60.0, (96, 2))   # above the demand at times
    orch._ev_charging_profiles = None
    orch._progress = None
    orch._bus_to_node = None
    seen = []

    def fake_solve(**kw):
        seen.append((kw["start_hour"], kw["hours"], kw["demand"], kw["sectoral_demand"]))
        return {"objective": 0.0, "boundary_conditions": {}}

    with patch.object(orch, "_solve_window", side_effect=fake_solve), \
            patch.object(orch, "_compute_derived_metrics"):
        orch._run_operational_dispatch(year=2025, year_idx=0, num_years=1,
                                       demand=demand, hours=96, num_nodes=2)
    assert len(seen) >= 2
    old_series = create_sectoral_demand(demand, DISTRIBUTION, ["homes", "industry"])
    for start, hours, net, sectoral in seen:
        gross = demand[start:start + hours]
        rooftop = orch._rooftop_generation[start:start + hours]
        ratio = np.where(gross > 0, np.maximum(gross - rooftop, 0.0) / gross, 1.0)
        assert list(sectoral) == ["homes", "industry"]
        for sector, values in sectoral.items():
            # What the run's series, sliced and scaled, gave
            np.testing.assert_allclose(values, old_series[sector][start:start + hours] * ratio,
                                       rtol=1e-12, atol=1e-12)
        np.testing.assert_allclose(sectoral["homes"] + sectoral["industry"], net, rtol=1e-12)
        assert (net == 0.0).any()


@pytest.mark.parametrize("configured", [False, True])
def test_without_sectors_there_is_nothing_to_split(tmp_path, configured):
    orch = _orchestrator(tmp_path) if configured else _create_orchestrator(tmp_path=tmp_path)
    if not configured:
        assert orch._create_sector_shares(2) == {}
    orch._sector_shares = {} if not configured else orch._create_sector_shares(2)
    assert bool(orch._sectoral_of(np.ones((3, 2)))) is configured
