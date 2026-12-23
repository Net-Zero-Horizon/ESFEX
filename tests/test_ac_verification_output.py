"""The AC power flow verification of a DC dispatch reaches the results file."""

import json

import h5py
import numpy as np
import pytest

from esfex.api.results import summary
from esfex.io import ac_verification

STEPS = 365   # 24-h steps in a year


def _window(steps, voltages, flows):
    """A window's verification: *voltages* and *flows* by checked step."""
    ver = {
        "voltage_min_pu": 0.95, "voltage_max_pu": 1.05,
        "bus_id": ["Santa Clara 220", "Ñico"],
        "branch_id": ["L1", "DC", "T1", "free"],
        "branch_type": ["line", "dc_line", "transformer", "line"],
        "branch_from_bus": [0, 0, 0, 0], "branch_to_bus": [1, 1, 1, 1],
        "branch_rating": [100.0, 50.0, 200.0, 0.0],
        "series": ac_verification.empty_series(steps, 2, 4),
    }
    s = ver["series"]
    for t, v in voltages.items():
        s["converged"][t], s["max_mismatch"][t] = float(v is not None), 1e-8
        if v is not None:
            s["voltage_magnitude"][:, t] = v
            s["voltage_violations"][t] = sum(not 0.95 <= x <= 1.05 for x in v)
            s["branch_flow"][:, t] = flows[t]
            s["branch_overloads"][t] = flows[t][0] > 100
    return ver


def test_the_year_is_joined_in_time_and_written(tmp_path):
    """Three windows of 4 steps, the second failed: NaN in its steps, in
    those not checked and, but for `converged`, in those not converged."""
    w1 = _window(4, {1: (1.0, 0.94)}, {1: (110.0, 50.5, 90.0, 999.0)})
    w3 = _window(4, {0: (1.0, 0.97), 3: None}, {0: (80.0, 10.0, 180.0, 0.0)})
    ver = ac_verification.join_windows([(w1, 4), (None, 4), (w3, 4)])
    assert ac_verification.join_windows([(None, 4)]) is None

    path = tmp_path / "r.h5"
    with h5py.File(path, "w") as f:
        sc = f.create_group("detailed_results/year_2030_threshold_0")
        sc.attrs["year"] = 2030
        ac_verification.write(sc, ver)
    with h5py.File(path, "r") as f:
        g = f["detailed_results/year_2030_threshold_0/ac_power_flow"]
        nan = np.nan
        np.testing.assert_array_equal(
            g["converged"][()], [nan, 1, nan, nan, nan, nan, nan, nan, 1, nan, nan, 0])
        np.testing.assert_array_equal(
            g["branch_overloads"][()], [nan, 1, nan, nan, nan, nan, nan, nan, 0, nan, nan, nan])
        volts = g["voltage_magnitude"][()]
        assert volts.shape == (2, 12) and np.isfinite(volts).sum() == 4
        assert g["branch_flow"].shape == (4, 12) and g["branch_flow"][0, 1] == 110.0
        assert g["bus_id"].asstr()[()].tolist() == ["Santa Clara 220", "Ñico"]

    s = summary(path, sections=["ac_power_flow"])
    # 110 %: neither the DC line's 101 % nor the line without a rating
    assert s.years[0]["ac_power_flow"] == {
        "steps_checked": 3, "steps_converged": 2, "steps_with_voltage_violations": 1,
        "steps_with_overloads": 1, "voltage_limits_pu": [0.95, 1.05],
        "voltage_range_pu": [0.94, 1.0], "highest_loading": pytest.approx(1.1)}


def test_a_year_that_never_converged(tmp_path):
    path = tmp_path / "r.h5"
    with h5py.File(path, "w") as f:
        sc = f.create_group("detailed_results/year_2030_threshold_0")
        sc.attrs["year"] = 2030
        ac_verification.write(sc, _window(2, {0: None}, {}))
        f.create_group("detailed_results/year_2031_threshold_0").attrs["year"] = 2031
    y0, y1 = summary(path, sections=["ac_power_flow"]).years
    assert y0["ac_power_flow"]["steps_converged"] == 0
    assert y0["ac_power_flow"]["voltage_range_pu"] is None
    assert y0["ac_power_flow"]["highest_loading"] is None
    json.dumps(y0, allow_nan=False)
    assert y1["ac_power_flow"] is None   # a run without the verification


@pytest.mark.julia
@pytest.mark.parametrize("with_line_list", [True, False])
def test_the_verification_reaches_the_results_file(tmp_path, with_line_list):
    """Unit commitment in 60-step windows keeping 50, the second failed. The
    demand grows along the year, so each window's peak lies in the look-ahead
    the next window dispatches again: the step checked is a committed one."""
    from unittest.mock import patch

    from typer.testing import CliRunner

    from esfex.bridge.adapters import PowerSystemAdapter
    from esfex.cli import app
    from esfex.config.schema import TransmissionLineGeo
    from esfex.io.exporter import ResultsExporter
    from esfex.runner import Orchestrator
    from tests.test_window_result_plumbing import _case

    class FailsWindow2(PowerSystemAdapter):
        solves = 0

        def solve(self, *a, **kw):
            status = super().solve(*a, **kw)
            FailsWindow2.solves += 1
            return 0 if FailsWindow2.solves == 3 else status   # mid-term, window 1, window 2

    cfg = _case(tmp_path)
    cfg.n1_security.enabled = False
    cfg.simulation_mode = "unit_commitment"
    cfg.unit_commitment_hours = 8760
    np.savetxt(tmp_path / "demand.csv",
               np.array([70.0, 20.0]) * np.linspace(0.8, 1.0, 8760)[:, None], delimiter=",")
    for system in cfg.systems.values():
        system.power_flow_mode = "dcopf_ac_verify"
        if with_line_list:
            system.transmission_lines_geo = [TransmissionLineGeo(
                line_id="L", from_node=0, to_node=1, from_bus=0, to_bus=1,
                capacity_mw=200.0, voltage_kv=220.0,
                reactance_pu=0.1, resistance_pu=0.05, susceptance_pu=0.0)]
    with patch("esfex.runner.PowerSystemAdapter", FailsWindow2):
        res = Orchestrator(cfg, output_dir=tmp_path / "out").run(years=1)[0]
    assert res.failed_windows == [2]
    assert res.ac_power_flow is None   # released with the hourly results

    h5 = next((tmp_path / "out").glob("*.h5"))
    with h5py.File(h5, "r") as f:
        g = f["detailed_results/year_2025_threshold_0/ac_power_flow"]
        converged = g["converged"][()]
        # One step among those each solved window commits
        checked = np.isfinite(converged)
        assert [int(w) for w in np.flatnonzero(checked) // 50] == [0, 2, 3, 4, 5, 6, 7]
        assert np.nansum(converged) == 7
        volts = g["voltage_magnitude"][()]
        assert volts.shape == (2, STEPS)
        assert np.isfinite(volts[:, checked]).all() and np.isnan(volts[:, ~checked]).all()
        assert g["bus_id"].asstr()[()].tolist() == ["bus_0", "bus_1"]
        assert g["branch_id"].asstr()[()].tolist() == ["L" if with_line_list else "bus_0-bus_1"]
        assert g["branch_type"].asstr()[()].tolist() == ["line"]
        assert g["branch_rating"][()].tolist() == [200.0]
        # What the hydro of node 1 leaves of its load comes over the line
        flow = g["branch_flow"][0, checked]
        sent = np.abs(f["detailed_results/year_2025_threshold_0/power_flow"][0, 1, checked])
        assert (flow >= sent - 0.1).all() and flow.max() > 1.0
        assert (g["losses"][checked] > 0).any()

    out = CliRunner().invoke(app, ["summary", str(h5), "--section", "ac_power_flow", "--json"])
    ac = json.loads(out.stdout)["years"][0]["ac_power_flow"]
    assert ac["steps_checked"] == ac["steps_converged"] == 7
    assert ac["highest_loading"] == pytest.approx(flow.max() / 200.0)
    text = CliRunner().invoke(app, ["summary", str(h5), "--section", "ac_power_flow"]).stdout
    assert "7 of 7 steps checked converged" in text
    ResultsExporter(h5).to_csv(tmp_path / "csv")
    csv = tmp_path / "csv/year_2025_threshold_0/ac_power_flow/voltage_magnitude.csv"
    assert csv.exists()


@pytest.mark.julia
def test_a_transformer_between_two_levels_has_no_tap(tmp_path):
    """The 70 MW of a 230/138 kV transformer drop its low side by a few per
    cent. The ratio of its two voltages, 1.67, was taken as an off-nominal
    tap: the low side came out at 0.57 p.u."""
    from esfex.config.schema import BusConfig, TransformerConfig
    from esfex.runner import Orchestrator
    from tests.test_window_result_plumbing import _case

    cfg = _case(tmp_path)
    cfg.n1_security.enabled = False
    cfg.simulation_mode = "unit_commitment"
    cfg.unit_commitment_hours = 8760
    np.savetxt(tmp_path / "demand.csv", np.tile([0.0, 70.0], (8760, 1)), delimiter=",")
    for system in cfg.systems.values():
        system.power_flow_mode = "dcopf_ac_verify"
        system.nodes.nodes_connections = [0.0] * 4   # the transformer alone
        system.buses = [
            BusConfig(bus_id="hv", parent_node=0, voltage_kv=230.0, bus_type="slack"),
            BusConfig(bus_id="lv", parent_node=1, voltage_kv=138.0)]
        system.transformers = [TransformerConfig(
            name="T", from_node=0, to_node=1, from_bus=0, to_bus=1, from_voltage_kv=230.0,
            to_voltage_kv=138.0, rated_power_mva=200.0, impedance_pu=0.05)]
    Orchestrator(cfg, output_dir=tmp_path / "out").run(years=1)

    with h5py.File(next((tmp_path / "out").glob("*.h5")), "r") as f:
        g = f["detailed_results/year_2025_threshold_0/ac_power_flow"]
        checked = np.isfinite(g["converged"][()])
        assert checked.any() and (g["converged"][()][checked] == 1).all()
        volts = g["voltage_magnitude"][()][:, checked]
        assert (volts[0] == 1.0).all()
        assert ((volts[1] > 0.95) & (volts[1] <= 1.0)).all()
