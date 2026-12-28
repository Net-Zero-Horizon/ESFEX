"""What a dispatch window's input holds that does not depend on the window is
converted once.

The windows of a year run on one fleet and one network. Each of them converted
both again: every vector of every unit, the network, and each unit's
configuration rebuilt with the year's capacities.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from julia_deep_equal import deep_equal  # noqa: E402
from test_runner import _make_esfex_config, _make_generator, _make_node_config  # noqa: E402
from test_zones import _make_battery  # noqa: E402

from esfex.bridge.converters import StaticConversions  # noqa: E402
from esfex.config.schema import (  # noqa: E402
    FuelConfig,
    PenaltiesConfig,
    SystemConfig,
    TemporalConfig,
)


def test_a_result_is_kept_while_its_sources_are_equal():
    store, built = StaticConversions(), []

    def get(key, *sources):
        return store.get(key, sources, lambda: built.append(key) or object())

    gen = _make_generator("G", "Non-renewable", "Gas", [100.0, 50.0])
    first = get("g", gen, {"rated_power": [1.0, 2.0]})
    # Equal by value: other objects with the same content
    assert get("g", gen.model_copy(deep=True), {"rated_power": [1.0, 2.0]}) is first
    assert built == ["g"]
    # Another value of any source converts again, and that result is the one kept
    second = get("g", gen, {"rated_power": [1.0, 3.0]})
    assert second is not first
    assert get("g", gen, {"rated_power": [1.0, 3.0]}) is second
    assert get("g", gen, {"rated_power": [1.0, 2.0]}) is not first
    assert built == ["g", "g", "g"]
    # Each key has its own result
    assert get("h", gen, {"rated_power": [1.0, 2.0]}) is not get("g", gen, {"rated_power": [1.0, 2.0]})


def test_a_source_changed_in_place_converts_again():
    store = StaticConversions()
    gen = _make_generator("G", "Non-renewable", "Gas", [100.0, 50.0])
    units = {"rated_power": [1.0, 2.0]}
    first = store.get("g", (gen, units), object)
    assert store.get("g", (gen, units), object) is first
    units["rated_power"][1] = 5.0       # the same list with another value
    second = store.get("g", (gen, units), object)
    assert second is not first
    gen.ramp_up[0] = 0.25               # the same unit, a value of a list changed
    third = store.get("g", (gen, units), object)
    assert third is not second
    gen.fuel = "Oil"                    # the same unit, a field set
    assert store.get("g", (gen, units), object) is not third


def test_sources_that_cannot_be_compared_convert_every_time():
    store = StaticConversions()
    array = np.arange(4.0)
    assert store.get("a", (array,), object) is not store.get("a", (array,), object)


@pytest.mark.parametrize("step", [2, 3, 6, 24])
def test_a_window_averages_its_own_hours(step):
    """The rows of a window at the model's step are those of the whole
    profile averaged to it: no window averages the year again."""
    from types import SimpleNamespace

    from esfex.bridge.adapters import PowerSystemAdapter
    from esfex.utils.profiles import uniform_profile
    from esfex.utils.temporal import aggregate_to_resolution

    rng = np.random.default_rng(step)
    for profile in (rng.random((8760, 3)), uniform_profile(rng.random(8760), 4),
                    rng.random(8760), rng.random((2 * 8760, 2)), rng.random((8761, 2))):
        whole = aggregate_to_resolution(profile, target_hours=step)
        for year, start, steps in ((2025, 0, 12), (2025, 5 * step, 28), (2026, 4380, 28),
                                   (2025, 8760 - 3 * step, 28), (2025, 8759, 4)):
            window = SimpleNamespace(year=year, base_year=2025, start_hour=start, hours=steps)
            rows = PowerSystemAdapter._slice_availability(
                SimpleNamespace(_window_rows=lambda p, r, w=window: PowerSystemAdapter._window_rows(w, p, r)),
                profile, step)
            first = ((year - 2025) * 8760 + start) % len(profile) // step
            assert rows.shape == whole[first:first + steps].shape
            assert np.array_equal(rows, whole[first:first + steps])


# ── the input of a window ─────────────────────────────────────────────────

PROFILE = np.random.default_rng(7).uniform(0.2, 1.0, (8760, 2))
GAS = FuelConfig(name="Gas", emission_factor=0.2, price_base=10.0, price_growth_rate=0.1)

@pytest.fixture(scope="module")
def julia():
    """``(equal, is_same)``: equal field by field, and the same Julia object."""
    from esfex.bridge.julia_setup import get_julia

    return deep_equal(), get_julia().seval("(a, b) -> a === b")


def _system() -> SystemConfig:
    return SystemConfig(
        name="s", nodes=_make_node_config(2), fuels={"Gas": GAS},
        generators={
            "gas": _make_generator("Gas", "Non-renewable", "Gas", [40.0, 30.0]),
            "pv": _make_generator("PV", "Renewable", "Sun", [30.0, 10.0], fuel_cost=[0.0, 0.0]),
        },
        batteries={"bess": _make_battery("BESS", 2)})


def _input(system, store, start_hour=0, year=2025, units=None):
    from esfex.bridge.adapters import PowerSystemAdapter

    adapter = PowerSystemAdapter(
        config=system, demand=np.full((4, 2), 20.0), hours=4, num_nodes=2, year=year,
        base_year=2025, mode="economic_dispatch", start_hour=start_hour,
        availability_cache={"pv": PROFILE}, units_config=units or {},
        static_conversions=store)
    return adapter._create_input()


@pytest.mark.julia
def test_the_comparison_sees_one_changed_value(julia):
    """What the suite's guard (conftest) and the tests below rely on."""
    from esfex.bridge.julia_setup import get_julia

    equal, _ = julia
    jl = get_julia()
    built = _input(_system(), None)
    for change in ("x -> x.generators[1].ramp_up[2] += 1e-9",
                   "x -> x.generators[2].availability.data[3, 1] = 0.5",
                   "x -> x.batteries[1].capacity[1] = 0.0",
                   "x -> x.network.bus_to_node[2] = 1",
                   "x -> x.demand[4, 2] = NaN"):
        copy = jl.seval("deepcopy")(built)
        assert equal(built, copy)
        jl.seval(change)(copy)
        assert not equal(built, copy), change


@pytest.mark.julia
def test_the_windows_of_a_year_share_what_no_window_changes(julia):
    equal, is_same = julia
    system, store = _system(), StaticConversions()
    first, second = _input(system, store, 0), _input(system, store, 4)
    gas, pv = (first.generators[0], second.generators[0]), (first.generators[1], second.generators[1])
    # A unit without a profile is one struct
    assert is_same(*gas)
    assert is_same(first.batteries[0], second.batteries[0])
    assert is_same(first.network, second.network)
    # A unit with one has its vectors once and each window's profile
    assert not is_same(*pv)
    assert is_same(pv[0].rated_power, pv[1].rated_power)
    assert is_same(pv[0].ramp_up, pv[1].ramp_up)
    assert np.asarray(pv[0].availability) == pytest.approx(PROFILE[0:4])
    assert np.asarray(pv[1].availability) == pytest.approx(PROFILE[4:8])
    # The inflow it does not have is converted once
    assert is_same(pv[0].reservoir_inflow, pv[1].reservoir_inflow)
    assert np.asarray(pv[0].reservoir_inflow).shape == (4, 2)
    # Each input is what a window converts on its own
    assert equal(first, _input(system, StaticConversions(), 0))
    assert equal(second, _input(system, StaticConversions(), 4))
    assert not equal(first, second)
    # Without a store of the run, nothing comes from another window
    assert not is_same(_input(system, None).generators[0], _input(system, None).generators[0])


@pytest.mark.julia
def test_another_year_converts_what_it_changes(julia):
    equal, is_same = julia
    system, store = _system(), StaticConversions()
    ocgt = {"name": "OCGT", "type": "Non-renewable", "fuel": "Gas",
            "rated_power": [20.0, 0.0], "fuel_cost": [80.0, 80.0]}
    bess = {"name": "New BESS", "_type": "battery", "capacity": [40.0, 0.0],
            "MaxChargePower": [10.0, 0.0]}

    def units(gas_mw, ocgt_mw, bess_mwh):
        return {"gas": {"rated_power": [gas_mw, 30.0]},
                "bess": {"capacity": [150.0, 150.0]},
                "ocgt": {**ocgt, "rated_power": [ocgt_mw, 0.0]},
                "new_bess": {**bess, "capacity": [bess_mwh, 0.0]}}

    first = _input(system, store, 0, 2025, units(40.0, 20.0, 40.0))
    again = _input(system, store, 4, 2025, units(40.0, 20.0, 40.0))
    names = [str(g.name) for g in first.generators]
    assert names == ["Gas", "PV", "OCGT"]
    assert [str(b.name) for b in first.batteries] == ["BESS", "New BESS"]
    for i in (0, 2):
        assert is_same(first.generators[i], again.generators[i])
    for i in (0, 1):
        assert is_same(first.batteries[i], again.batteries[i])

    # The next year: more of three units, and the fuel's price grown two years
    later = _input(system, store, 0, 2027, units(55.0, 25.0, 60.0))
    assert list(later.generators[0].rated_power) == [55.0, 30.0]
    assert list(later.generators[2].rated_power) == [25.0, 0.0]
    assert list(later.batteries[1].capacity) == [60.0, 0.0]
    assert float(later.generators[0].fuel_cost[0]) == pytest.approx(1.21 * float(first.generators[0].fuel_cost[0]))
    assert float(later.generators[2].fuel_cost[0]) == pytest.approx(1.21 * 80.0)
    assert equal(later, _input(system, StaticConversions(), 0, 2027, units(55.0, 25.0, 60.0)))
    # What the year did not change is still the one struct (a generator is
    # converted again in another year: its fuel's price may have grown)
    assert is_same(first.network, later.network)
    assert is_same(first.batteries[0], later.batteries[0])
    # And the first year again is converted again, to the same input
    assert equal(first, _input(system, store, 0, 2025, units(40.0, 20.0, 40.0)))


@pytest.mark.julia
def test_a_unit_or_a_line_edited_between_two_windows_is_converted_again(julia):
    equal, _ = julia
    system, store = _system(), StaticConversions()
    first = _input(system, store)
    system.generators["gas"].ramp_up[0] = 0.25
    system.batteries["bess"].efficiency_charge = [0.8, 0.8]
    system.nodes.nodes_connections[1] = 123.0
    edited = _input(system, store)
    assert float(edited.generators[0].ramp_up[0]) == 0.25
    assert list(edited.batteries[0].charge_efficiency) == [0.8, 0.8]
    assert equal(edited, _input(system, StaticConversions()))
    assert not equal(edited, first)


@pytest.mark.julia
def test_every_window_of_a_run_gets_the_input_it_would_convert_alone(tmp_path, monkeypatch, julia):
    """Eight days in windows a day apart, with a profile, a battery and a unit
    with a minimum output: each window's input, built with what the run has
    kept, against the same window converting everything. A model that wrote
    to its input would show in the windows after it."""
    from esfex.bridge import adapters
    from esfex.runner import Orchestrator

    equal, _ = julia
    days, step = 8, 3
    np.savetxt(tmp_path / "demand.csv", np.resize([60.0, 90.0, 120.0, 80.0], 8760))
    np.savetxt(tmp_path / "pv.csv", PROFILE[:, 0])
    system = SystemConfig(
        name="s", nodes=_make_node_config(1), fuels={"Gas": GAS},
        demand_path=str(tmp_path / "demand.csv"),
        penalties=PenaltiesConfig(loss_of_load=10000.0),
        generators={
            "base": _make_generator("Base", "Non-renewable", "Uranium", [100.0], fuel_cost=[5.0],
                                    min_power=[0.5], min_up=[6], degradation_rate=[0.0]),
            "gas": _make_generator("Gas", "Non-renewable", "Gas", [200.0], fuel_cost=[100.0]),
            "pv": _make_generator("PV", "Renewable", "Sun", [80.0], fuel_cost=[0.0],
                                  availability_file=str(tmp_path / "pv.csv")),
        },
        batteries={"bess": _make_battery("BESS", 1)})
    cfg = _make_esfex_config(
        system, simulation_mode="unit_commitment", unit_commitment_hours=24 * days,
        temporal=TemporalConfig(resolution_hours=step, rolling_horizon_hours=48, overlap_hours=24))

    stores, differ = [], []
    create_input = adapters.PowerSystemAdapter._create_input

    def checked(self):
        kept = create_input(self)
        stores.append(self._static)
        self._static = StaticConversions()
        if not equal(kept, create_input(self)):
            differ.append(self.start_hour)
        self._static = stores[-1]
        return kept

    monkeypatch.setattr(adapters.PowerSystemAdapter, "_create_input", checked)
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    (res,) = orch.run(years=1, start_year=2025)
    assert res.feasible and not res.failed_windows
    assert len(stores) == days - 1      # windows of two days, a day apart
    assert all(s is stores[0] for s in stores) and isinstance(stores[0], StaticConversions)
    assert differ == []
