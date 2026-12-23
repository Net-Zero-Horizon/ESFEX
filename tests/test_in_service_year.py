"""Existing units that enter service after the first year (in_service_year).

A plant under construction could not be declared: an existing unit had only
its age at the start, so it was in service from the first year. With the
calendar year it enters, it does not exist before (no output, no capacity, no
fixed O&M) and ages from that year.
"""

import os
import sys

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import _make_battery, _make_system_config  # noqa: E402

from esfex.config.schema import (  # noqa: E402
    MasterProblemConfig,
    PenaltiesConfig,
    TemporalConfig,
    unit_ages,
)
from esfex.runner import Orchestrator, existing_power_in_service  # noqa: E402


def _gen(name="Gas", power=(100.0,), **kw):
    kw = {"degradation_rate": [0.0] * len(power), **kw}
    return _make_generator(name, "Non-renewable", "Gas", list(power), **kw)


def _system(gens, bats=None, nodes=1, **update):
    sysc = _make_system_config(num_nodes=nodes, coords=[(21.0, -80.0 + i) for i in range(nodes)],
                               generators=gens, batteries=bats or {})
    return sysc.model_copy(update=update)


def test_the_age_follows_from_the_year():
    unit = _gen(power=(10.0, 10.0, 10.0), initial_age=[5, 5, 5], in_service_year=[2028, 0, 2015])
    # Under construction, not given (initial_age holds), in service since 2015
    assert unit_ages(unit, 2025) == [-3, 5, 10]
    assert unit_ages(_gen(initial_age=[7]), 2025) == [7]
    # One value for every node
    assert unit_ages(_gen(power=(1.0, 1.0), initial_age=[5, 5], in_service_year=[2027]),
                     2025) == [-2, -2]


def test_a_negative_age_asks_for_the_year():
    with pytest.raises(ValueError, match="in_service_year"):
        _gen(initial_age=[-3])
    with pytest.raises(ValueError, match="calendar year"):
        _gen(in_service_year=[-1])


def test_no_power_before_the_year():
    unit = {"rated_power": [100.0], "life_time": [10], "initial_age": [-2],
            "degradation_rate": [0.1]}
    power = [existing_power_in_service(unit, "rated_power", 1, y)[0] for y in (0, 1, 2, 3, 12)]
    assert power == pytest.approx([0.0, 0.0, 100.0, 90.0, 0.0])


def test_a_renewable_under_construction_is_not_in_the_initial_share(tmp_path):
    solar = _make_generator("Solar", "Renewable", "Sun", [50.0], in_service_year=[2027])
    orch = Orchestrator(_make_esfex_config(_system({"gas": _gen(), "solar": solar})),
                        output_dir=tmp_path)
    orch._set_unit_ages(2025, [2025, 2026, 2027])
    assert orch._calculate_initial_re_penetration(np.full((24, 1), 100.0)) == 0.0
    orch._set_unit_ages(2027, [2027])
    assert orch._calculate_initial_re_penetration(np.full((24, 1), 100.0)) > 0.4


def test_benders_refuses_units_under_construction(tmp_path):
    cfg = _make_esfex_config(_system({"gas": _gen(in_service_year=[2027])}),
                             simulation_mode="development",
                             master_problem=MasterProblemConfig(solver_method="benders"))
    orch = Orchestrator(cfg, output_dir=tmp_path)
    with pytest.raises(ValueError, match="Benders"):
        orch._set_unit_ages(2025, [2025, 2026, 2027])
    orch._set_unit_ages(2027, [2027])  # in service from the first year


def _hydro(tmp_path, **kw):
    """5 MW of inflow, no spillage: with the reservoir but not its turbines
    in the model, the inflow would have no way out."""
    inflow = tmp_path / "inflow.csv"
    np.savetxt(inflow, np.full(3 * 8760, 5.0))
    return _make_generator(
        "Hydro", "Renewable", "Water", [20.0], degradation_rate=[0.0], fuel_cost=[0.0],
        maintenance_cost=[0.0], reservoir_capacity=[4000.0], reservoir_initial_level=[0.5],
        reservoir_min_level=[0.1], reservoir_max_level=[1.0], reservoir_spillage_allowed=False,
        reservoir_inflow_file=str(inflow),
        **kw)


@pytest.mark.julia
@pytest.mark.parametrize("mode", ["development", "development_myopic", "economic_dispatch"])
def test_units_serve_from_their_year(tmp_path, mode):
    """Three years from 2025, 50 MW: dear oil from the start, cheap gas and a
    battery in service in 2026, a reservoir plant in 2027."""
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(3 * 8760, 50.0))
    bess = _make_battery("BESS", 1).model_copy(update=dict(
        capacity=[40.0], MaxChargePower=[10.0], MaxDischargePower=[10.0], rated_power=[10.0],
        degradation_rate=[0.0], life_time=[15], in_service_year=[2026]))
    sysc = _system(
        {"oil": _gen("Oil", fuel_cost=[200.0]),
         "gas": _gen("Gas", fuel_cost=[20.0], in_service_year=[2026]),
         "hydro": _hydro(tmp_path, in_service_year=[2027])},
        {"bess": bess}, demand_path=str(demand),
        penalties=PenaltiesConfig(loss_of_load=10000.0))
    kw = {}
    if mode.startswith("development"):
        kw["master_problem"] = MasterProblemConfig(
            planning_mode="myopic" if mode.endswith("myopic") else "perfect_foresight")
    cfg = _make_esfex_config(sysc, simulation_mode=mode.split("_myopic")[0],
                             temporal=TemporalConfig(resolution_hours=24,
                                                     rolling_horizon_hours=720,
                                                     overlap_hours=0), **kw)
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    results = orch.run(years=3, start_year=2025, keep_arrays=True)
    assert [r.year for r in results] == [2025, 2026, 2027]
    names = list(orch._gen_names)
    mean = [[float(np.mean(r.gen_output[names.index(u)].sum(axis=0)))
             for u in ("Oil", "Gas", "Hydro")] for r in results]
    assert mean[0] == pytest.approx([50.0, 0.0, 0.0], abs=1e-3)
    # From 2026 the battery's losses are served too
    assert mean[1] == pytest.approx([0.0, 50.0, 0.0], abs=0.1)
    assert mean[2][0] == pytest.approx(0.0, abs=1e-3) and mean[2][2] > 1.0
    stored = [float(np.max(r.bat_soc)) for r in results]
    assert stored[0] == 0.0 and min(stored[1:]) > 4.0
    for r in results:
        assert float(np.max(r.load_shed_array)) == pytest.approx(0.0, abs=1e-3)
        assert all(v == pytest.approx(0.0, abs=1e-6) for v in r.retirements.values())
    import h5py
    (h5_path,) = (tmp_path / "out").rglob("*.h5")
    with h5py.File(h5_path, "r") as f:
        rated = [float(np.sum(f[f"detailed_results/year_{y}_threshold_0/generation/Gas"]
                              .attrs["rated_power"])) for y in (2025, 2026, 2027)]
    assert rated == pytest.approx([0.0, 100.0, 100.0])


@pytest.mark.usefixtures("qapp")
class TestStudio:
    @staticmethod
    def _model():
        from esfex.visualization.data.gui_model import GuiModel

        model = GuiModel()
        model.add_node(name="A")
        return model, model.add_bus(0, name="B1")

    def test_saved_only_where_a_unit_gives_it(self, tmp_path):
        import yaml

        from esfex.config import load_config
        from esfex.visualization.data.serializer import (
            config_to_global_settings,
            config_to_gui_states,
            gui_state_to_yaml,
        )

        bats = {"late": _make_battery("Late", 1).model_copy(update=dict(in_service_year=[2030])),
                "now": _make_battery("Now", 1)}
        cfg = _make_esfex_config(_system({"gas": _gen(in_service_year=[2028]),
                                          "oil": _gen("Oil")}, bats))
        states = config_to_gui_states(cfg)
        (state,) = states.values()
        assert {g.name: g.in_service_year for g in state.generators.values()} == \
            {"Gas": 2028, "Oil": 0}
        assert {b.name: b.in_service_year for b in state.batteries.values()} == \
            {"Late": 2030, "Now": 0}
        out = tmp_path / "s.yaml"
        gui_state_to_yaml(states, cfg, out, global_settings=config_to_global_settings(cfg))
        (saved,) = yaml.safe_load(out.read_text())["systems"].values()
        (back,) = load_config(out).systems.values()
        assert saved["generators"]["gas"]["in_service_year"] == [2028]
        assert saved["batteries"]["late"]["in_service_year"] == [2030]
        assert back.generators["gas"].in_service_year == [2028]
        assert back.batteries["late"].in_service_year == [2030]
        assert not any(back.generators["oil"].in_service_year)
        assert not any(back.batteries["now"].in_service_year)

    @pytest.mark.parametrize("kind", ["generator", "battery"])
    def test_form_writes_the_year(self, kind):
        from esfex.visualization.panels.battery_form import BatteryForm
        from esfex.visualization.panels.generator_form import GeneratorForm

        model, bus = self._model()
        if kind == "generator":
            iid = model.add_generator_instance("gas", "Gas", "Non-renewable", "Gas", bus=bus)
            form, units = GeneratorForm(model), model.state.generators
        else:
            iid = model.add_battery_instance("b", "B", bus=bus)
            form, units = BatteryForm(model), model.state.batteries
        form.load_element(iid)
        assert form._in_service_year.text() == form._in_service_year.specialValueText()
        form._in_service_year.setValue(2029)
        assert units[iid].in_service_year == 2029
        form.load_element(iid)
        assert form._in_service_year.value() == 2029

    def test_units_of_different_years_are_not_merged(self):
        from esfex.visualization.data.validation import find_infrastructure_simplifications

        model, bus = self._model()
        for i, year in enumerate((0, 0, 2028)):
            model.add_generator_instance(f"g{i}", f"G{i}", "Non-renewable", "Gas", bus=bus,
                                         rated_power=10.0, in_service_year=year)
        (s,) = find_infrastructure_simplifications(model.state, "bus")
        assert len(s.instance_ids) == 2
