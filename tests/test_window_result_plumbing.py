"""Rolling-horizon window results reach YearResults and the HDF5 file.

``_solve_window`` built its result dict by hand and left out the reservoir
series, battery spillage, the inertia deficit and every
N-1 result, so those YearResults fields stayed empty and their HDF5 groups
were never written. The other tests mock ``_solve_window``; this one runs the
real windows (HiGHS) on a small case with a reservoir and N-1 enabled.
"""

import sys

import h5py
import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator, _make_node_config  # noqa: E402
from test_zones import _make_battery  # noqa: E402

from esfex.config.schema import N1SecurityConfig, SystemConfig, TemporalConfig  # noqa: E402

STEPS = 365   # 24-h steps in a year


def _case(tmp_path):
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.tile([70.0, 20.0], (8760, 1)), delimiter=",")
    inflow = tmp_path / "inflow.csv"
    np.savetxt(inflow, np.full((8760, 1), 3.0))   # MW-eq, above 1
    gas = _make_generator("Gas", "Non-renewable", "Gas", [100.0, 0.0],
                          degradation_rate=[0.0, 0.0], start_up_cost=[0.0, 0.0],
                          initial_age=[0, 0], fuel_cost=[50.0, 50.0])
    diesel = _make_generator("Diesel", "Non-renewable", "Diesel", [30.0, 0.0],
                             degradation_rate=[0.0, 0.0], start_up_cost=[0.0, 0.0],
                             initial_age=[0, 0], fuel_cost=[200.0, 200.0])
    hydro = _make_generator(
        "Hydro", "Renewable", "Water", [0.0, 20.0],
        degradation_rate=[0.0, 0.0], start_up_cost=[0.0, 0.0], initial_age=[0, 0],
        fuel_cost=[0.0, 0.0],
        reservoir_capacity=[0.0, 2000.0], reservoir_initial_level=[0.0, 0.5],
        reservoir_min_level=[0.0, 0.0], reservoir_max_level=[0.0, 1.0],
        reservoir_turbine_efficiency=[1.0, 1.0], reservoir_evaporation_rate=[0.0, 0.0],
        reservoir_pump_capacity=[0.0, 0.0], reservoir_pump_efficiency=[0.0, 0.0],
        reservoir_inflow_file=str(inflow),
    )
    bat = _make_battery("BESS", 2).model_copy(update=dict(
        capacity=[20.0, 0.0], MaxChargePower=[5.0, 0.0], MaxDischargePower=[5.0, 0.0],
        rated_power=[5.0, 0.0], degradation_rate=[0.0, 0.0],
        invest_max_power=[0.0, 0.0], invest_max_capacity=[0.0, 0.0]))
    # Two nodes linked by a 200 MW connection (no line list)
    sysc = SystemConfig(name="TestSystem", nodes=_make_node_config(2),
                        generators={"gas": gas, "diesel": diesel, "hydro": hydro},
                        batteries={"bess": bat}, demand_path=str(demand))
    return _make_esfex_config(
        sysc, simulation_mode="economic_dispatch",
        n1_security=N1SecurityConfig(enabled=True, apply_to_modes=["economic_dispatch"]),
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=1440,
                                overlap_hours=240))


@pytest.mark.julia
def test_window_results_reach_year_results_and_hdf5(tmp_path):
    from esfex.runner import Orchestrator

    orch = Orchestrator(_case(tmp_path), output_dir=tmp_path / "out")
    res = orch.run(years=1, keep_arrays=True)[0]

    assert res.gen_output.shape == (3, 2, STEPS)
    # Reservoir series: committed steps only, like the other arrays
    assert res.reservoir_level is not None and res.reservoir_level.shape == (3, 2, STEPS)
    assert res.reservoir_spillage is not None and res.reservoir_spillage.shape == (3, 2, STEPS)
    assert res.reservoir_pump is not None
    assert res.reservoir_level[2, 1, 0] == pytest.approx(1000.0, rel=1e-6)
    assert res.bat_spillage is not None and res.bat_spillage.shape[-1] == STEPS
    assert res.loss_of_inertia is not None and res.loss_of_inertia.shape == (STEPS,)
    # N-1: the 30 MW diesel and the 5 MW battery cannot cover the loss of
    # the gas unit, so the generation reserve binds in every step.
    assert res.n1_gen_reserve_duals is not None
    assert res.n1_gen_reserve_duals.shape == (STEPS,)
    assert np.all(np.abs(res.n1_gen_reserve_duals) > 1e-6)
    assert res.n1_binding_contingencies

    h5 = next((tmp_path / "out").glob("*.h5"))
    with h5py.File(h5, "r") as f:
        sc = f["detailed_results/year_2025_threshold_0"]
        for group in ("reservoir_level", "reservoir_spillage", "reservoir_pump",
                      "battery_spillage"):
            assert group in sc, group
        assert sc["reservoir_level/TestSystem - Hydro"].shape == (2, STEPS)
        assert sc["loss_of_inertia"].shape == (STEPS,)
        n1 = sc["n1_security"]
        assert n1["gen_reserve_duals"].shape == (STEPS,)
        assert len(n1["binding_contingencies"]) > 0



@pytest.mark.julia
def test_a_failed_window_keeps_the_year_in_time(tmp_path):
    """The second window of the year does not solve: the results file keeps
    every step of the year, with that window's steps NaN, records the failed
    window and the steps the totals cover, and the summary says so."""
    from unittest.mock import patch

    from esfex.api.results import summary
    from esfex.bridge.adapters import PowerSystemAdapter
    from esfex.runner import Orchestrator

    class FailsWindow2(PowerSystemAdapter):
        solves = 0

        def solve(self, *a, **kw):
            status = super().solve(*a, **kw)
            FailsWindow2.solves += 1
            return 0 if FailsWindow2.solves == 3 else status   # mid-term, window 1, window 2

    cfg = _case(tmp_path)
    cfg.n1_security.enabled = False
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    with patch("esfex.runner.PowerSystemAdapter", FailsWindow2):
        res = orch.run(years=1, keep_arrays=True)[0]

    # 60-step windows keeping 50: window 2 is steps 50-99
    failed = np.zeros(STEPS, dtype=bool)
    failed[50:100] = True
    assert res.failed_windows == [2]
    assert res.dispatched_steps == STEPS - 50 and res.year_steps == STEPS
    assert res.gen_output.shape == (3, 2, STEPS)
    assert np.isnan(res.gen_output[..., failed]).all()
    assert not np.isnan(res.gen_output[..., ~failed]).any()
    # Derived metrics over the dispatched steps, NaN in the others
    assert np.isnan(res.capacity_factor[..., failed]).all()
    assert not np.isnan(res.capacity_factor[..., ~failed]).any()
    steps = np.concatenate([t["prices_weights"][:, 2]
                            for t in res.technology_selling_prices.values()])
    assert not failed[steps.astype(int)].any() and steps.max() >= 100

    h5 = next((tmp_path / "out").glob("*.h5"))
    with h5py.File(h5, "r") as f:
        sc = f["detailed_results/year_2025_threshold_0"]
        assert sc.attrs["failed_windows"].tolist() == [2]
        assert sc.attrs["dispatched_steps"] == STEPS - 50
        assert sc.attrs["year_steps"] == STEPS
        gas = sc["generation/TestSystem - Gas"][()]
        assert gas.shape == (2, STEPS) and np.isnan(gas[:, failed]).all()
        assert np.isnan(sc["nodal_electricity_prices"][()][:, failed]).all()
    from esfex.visualization.scripting_api import ESFEXAPI
    loaded = ESFEXAPI.load_results(h5)["summary"][2025]
    assert loaded["failed_windows"] == [2] and loaded["dispatched_steps"] == STEPS - 50
    s = summary(h5)
    y = s.years[0]
    assert y["dispatch"] == {"failed_windows": [2], "dispatched_steps": STEPS - 50,
                             "year_steps": STEPS}
    assert y["shedding"]["hours"] is not None
    assert any(c["code"] == "infeasible_year" and "50 of 365 steps" in c["message"]
               for c in s.checks)

class TestPrimaryEnergyWindowMerge:
    """Primary-energy results of the rolling-horizon windows were summed
    element-wise, overlap included and with no kept fraction on the costs
    (about 2x with 48 h windows / 24 h overlap), and windows with a different
    number of fuel periods (the last, shorter one) crashed the year with a
    broadcast error."""

    def _run(self, tmp_path, hours=130):
        from unittest.mock import patch

        from tests.test_results_hdf5_fixes import _rolling_orch

        orch = _rolling_orch(tmp_path, hours=hours)
        t = orch.config.temporal
        t.rolling_horizon_hours, t.overlap_hours, t.primary_energy_resolution = 72, 24, 24
        windows = []

        def fake_solve(**kw):
            n, keep = kw["hours"], kw["keep_hours"]
            windows.append((kw["start_hour"], n))
            # One unit of fuel per step
            per_step = np.ones(n)
            return {
                "objective": 0.0,
                "primary_energy": {
                    "step_series": {
                        "total_fuel_supply": {"gas": per_step},
                        "total_ne_demand_satisfied": {"gas": per_step * 2},
                        "total_loss_of_supply": {"gas": per_step * 0},
                        # Half a unit per step overflows; the first window had
                        # no scheduled arrival and reports none
                        "total_arrival_overflow":
                            {"gas": per_step * 0.5} if len(windows) > 1 else {},
                        "transport_flows": {"gas": np.vstack([per_step, per_step * 3])},
                    },
                    "final_storage_levels": {"gas": np.array([float(len(windows))])},
                    # The window's costs cover its committed steps only
                    "total_fuel_cost": float(keep), "total_transport_cost": 2.0 * keep,
                    "total_loss_penalty": 0.0,
                    # Fuel burnt per step: the window's start step + step
                    "fuel_for_power": {"Gas plant": np.vstack(
                        [kw["start_hour"] + np.arange(n, dtype=float)] * 2)},
                },
            }

        with patch.object(orch, "_solve_window", side_effect=fake_solve), \
                patch.object(orch, "_compute_derived_metrics"):
            yr = orch._run_operational_dispatch(
                year=2025, year_idx=0, num_years=1,
                demand=np.ones((hours, 2)), hours=hours, num_nodes=2,
            )
        return yr.primary_energy, windows

    def test_committed_steps_only_with_a_short_last_window(self, tmp_path):
        pe, windows = self._run(tmp_path)
        # 72-step windows every 48 steps; the last one has 34 steps (2 periods)
        assert [n for _, n in windows] == [72, 72, 34]
        expected = np.array([24.0, 24, 24, 24, 24, 10])   # 130 steps, 24-step periods
        np.testing.assert_allclose(pe["total_fuel_supply"]["gas"], expected)
        np.testing.assert_allclose(pe["total_ne_demand_satisfied"]["gas"], expected * 2)
        np.testing.assert_allclose(pe["total_arrival_overflow"]["gas"],
                                   [0.0, 0.0, 12.0, 12.0, 12.0, 5.0])
        np.testing.assert_allclose(pe["transport_flows"]["gas"],
                                   np.vstack([expected, expected * 3]))
        # Costs: summed over the windows (48 + 48 + 34 committed steps)
        assert pe["total_fuel_cost"] == pytest.approx(130.0)
        assert pe["total_transport_cost"] == pytest.approx(260.0)
        # Fuel for power: the committed steps of each window, joined
        np.testing.assert_allclose(pe["fuel_for_power"]["Gas plant"],
                                   np.vstack([np.arange(130.0)] * 2))
        # End-of-year tank levels from the last window
        assert pe["final_storage_levels"]["gas"].tolist() == [3.0]

    def test_a_period_counts_what_its_kept_steps_took(self):
        """A period's purchase may be taken in any of its steps. 48-step
        windows keeping 42, 24-step periods: the first window buys its second
        day's 24 in step 30 (kept), the second one 6 in its step 3 (step 45 of
        the year, kept) and 5 in its step 45 (overlap tail, not kept). The
        periods got the kept share of each window's period totals instead
        (18 of the 24)."""
        from esfex.runner import _merge_pe_windows

        def window(bought):
            steps = np.zeros(48)
            for step, quantity in bought.items():
                steps[step - 1] = quantity
            return ({"step_series": {"total_fuel_supply": {"gas": steps}}}, 48, 42)

        merged = _merge_pe_windows([window({30: 24.0}), window({3: 6.0, 45: 5.0})], 24)
        np.testing.assert_allclose(merged["total_fuel_supply"]["gas"], [0.0, 30.0, 0.0, 0.0])

    def test_a_failed_window_leaves_its_steps_empty(self):
        """A window that failed to solve has no fuel result: its steps are
        NaN in the joined series, a period sums the steps that were solved
        (NaN when none was), and the window adds no cost. Tank levels come
        from the last window that solved."""
        from esfex.runner import _merge_pe_windows

        def window(level):
            return ({"step_series": {"total_fuel_supply": {"gas": np.ones(24)}},
                     "total_fuel_cost": 12.0, "final_storage_levels": {"gas": level},
                     "fuel_for_power": {"Gas plant": np.ones((2, 24))}}, 24, 12)

        merged = _merge_pe_windows(
            [window(1.0), (None, 24, 12), (None, 24, 12), window(4.0)], 24)
        # 48 steps in 24-step periods: steps 0-11 and 36-47 solved
        np.testing.assert_allclose(merged["total_fuel_supply"]["gas"], [12.0, 12.0])
        assert merged["total_fuel_cost"] == pytest.approx(24.0)
        assert merged["final_storage_levels"]["gas"] == 4.0
        burnt = merged["fuel_for_power"]["Gas plant"]
        assert burnt.shape == (2, 48)
        assert np.isnan(burnt[:, 12:36]).all() and (burnt[:, :12] == 1).all()

        merged = _merge_pe_windows([window(1.0), (None, 24, 24), window(2.0)], 12)
        # 12-step periods: the second and third lie wholly in the failed window
        supply = merged["total_fuel_supply"]["gas"]
        assert supply[0] == supply[3] == 12.0
        assert np.isnan(supply[1]) and np.isnan(supply[2])


@pytest.mark.julia
@pytest.mark.parametrize("with_line_list", [True, False])
def test_an_ac_relaxation_reaches_the_results_file(tmp_path, with_line_list):
    """SOC with Clarabel: flows and losses computed from the voltages, prices
    from the conic duals, and no angles, which the relaxation does not have.
    The network is a line, or only the 200 MW of the connection matrix."""
    from esfex.config.schema import TransmissionLineGeo
    from esfex.runner import Orchestrator

    cfg = _case(tmp_path)
    cfg.n1_security.enabled = False
    cfg.solver.name = "clarabel"
    for system in cfg.systems.values():
        system.power_flow_mode = "acopf_soc"
        if with_line_list:
            system.transmission_lines_geo = [TransmissionLineGeo(
                line_id="L", from_node=0, to_node=1, from_bus=0, to_bus=1,
                capacity_mw=200.0, voltage_kv=220.0,
                reactance_pu=0.1, resistance_pu=0.05, susceptance_pu=0.0)]
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    res = orch.run(years=1, keep_arrays=True)[0]
    assert res.failed_windows == []
    assert res.load_shed == pytest.approx(0.0, abs=1.0)

    with h5py.File(next((tmp_path / "out").glob("*.h5")), "r") as f:
        sc = f["detailed_results/year_2025_threshold_0"]
        assert "voltage_angle" not in sc and "voltage_magnitude" in sc
        flow, losses = sc["power_flow"][()], sc["line_losses"][()]
        prices = sc["nodal_electricity_prices"][()]
        lost = sc.attrs["transmission_losses"]
    # What the hydro of node 1 leaves of its 20 MW of load comes over the line
    assert np.abs(flow).max() > 1.0
    assert np.isfinite(losses).all() and losses.sum() > 0
    assert lost == pytest.approx(losses.sum() * 24, rel=1e-6)
    assert np.isfinite(prices).all() and prices.max() > 40.0


@pytest.mark.julia
def test_ac_verification_runs_on_a_network_given_by_its_matrix(tmp_path, monkeypatch):
    """The verification skipped a system without a list of lines."""
    from esfex.runner import Orchestrator

    cfg = _case(tmp_path)
    cfg.n1_security.enabled = False
    cfg.simulation_mode = "unit_commitment"
    for system in cfg.systems.values():
        system.power_flow_mode = "dcopf_ac_verify"
    checks = []
    verify = Orchestrator._run_ac_verification
    monkeypatch.setattr(Orchestrator, "_run_ac_verification",
                        lambda self, *a: checks.append(verify(self, *a)) or checks[-1])
    Orchestrator(cfg, output_dir=tmp_path / "out").run(years=1)
    assert checks
    for check in checks:
        assert check["converged_count"] == check["hours_checked"] > 0
    # The load of node 0 or 1 comes over the connection, with its losses
    assert sum(sum(c["total_p_losses_mw"]) for c in checks) > 0
