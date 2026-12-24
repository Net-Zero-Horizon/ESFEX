"""
Tests for esfex.runner module.

Focuses on helper methods of the Orchestrator class that can be
tested with mocking, without requiring Julia or real file I/O.
"""

import logging
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock, patch, PropertyMock

import numpy as np
import pytest

from esfex.config.schema import (
    GeneratorConfig,
    MetaNetworkConfig,
    NodeConfig,
    PenaltiesConfig,
    ESFEXConfig,
    SolverConfig,
    SystemConfig,
    TemporalConfig,
)
from esfex.runner import Orchestrator, SimulationState, YearResults
from esfex.utils.temporal import HOURS_STD_YEAR


# ---------------------------------------------------------------------------
# Helpers for building mock configs
# ---------------------------------------------------------------------------

def _make_generator(name, gen_type, fuel, rated_power, **overrides):
    """Build a minimal GeneratorConfig for 2 nodes."""
    n = len(rated_power)
    defaults = dict(
        name=name,
        type=gen_type,
        fuel=fuel,
        life_time=[25] * n,
        initial_age=[5] * n,
        degradation_rate=[0.01] * n,
        decommissioning_cost=[1000.0] * n,
        rated_power=rated_power,
        min_power=[0.0] * n,
        min_up=[0] * n,
        min_down=[0] * n,
        ramp_up=[1.0] * n,
        ramp_down=[1.0] * n,
        eff_at_rated=[0.45] * n,
        eff_at_min=[0.40] * n,
        inertia=[6.0] * n,
        start_up_cost=[500.0] * n,
        fuel_cost=[50.0] * n,
        fixed_cost=[5.0] * n,
        maintenance_cost=[10.0] * n,
        invest_cost=[1e6] * n,
    )
    defaults.update(overrides)
    return GeneratorConfig(**defaults)


def _make_node_config(num_nodes=2):
    """Build a minimal NodeConfig for *num_nodes* nodes."""
    connections = [0.0] * (num_nodes * num_nodes)
    for i in range(num_nodes):
        for j in range(num_nodes):
            if i != j:
                connections[i * num_nodes + j] = 200.0
    return NodeConfig(
        nodes_connections=connections,
        reserve_static=[10.0] * num_nodes,
        reserve_dynamic=[20.0] * num_nodes,
        reserve_duration=[2] * num_nodes,
        losses=[0.001] * num_nodes,
        transference_invest_cost=[13000.0] * num_nodes,
        transference_invest_max=[100.0] * num_nodes,
    )


def _make_system_config(num_nodes=2, generators=None, batteries=None, name="test_sys"):
    """Build a minimal SystemConfig."""
    if generators is None:
        generators = {
            "gas": _make_generator("Gas", "Non-renewable", "Gas", [100.0, 50.0]),
            "solar": _make_generator("Solar", "Renewable", "Sun", [50.0, 80.0]),
        }
    if batteries is None:
        batteries = {}
    return SystemConfig(
        name=name,
        nodes=_make_node_config(num_nodes),
        generators=generators,
        batteries=batteries,
    )


def _make_esfex_config(system_config=None, **overrides):
    """Build a minimal ESFEXConfig."""
    sys_cfg = system_config or _make_system_config()
    defaults = dict(
        meta_network=MetaNetworkConfig(systems=[sys_cfg.name]),
        systems={sys_cfg.name: sys_cfg},
    )
    defaults.update(overrides)
    return ESFEXConfig(**defaults)


def _create_orchestrator(config=None, tmp_path=None):
    """Create an Orchestrator with mocked output directory."""
    cfg = config or _make_esfex_config()
    output_dir = tmp_path or Path("/tmp/esfex_test_output")
    return Orchestrator(cfg, output_dir=output_dir)


# ---------------------------------------------------------------------------
# Tests: SimulationState dataclass
# ---------------------------------------------------------------------------

class TestSimulationState:
    def test_basic_creation(self):
        state = SimulationState(year=2025, base_year=2025, units_config={"gen0": {}})
        assert state.year == 2025
        assert state.base_year == 2025
        assert state.cumulative_investments == {}
        assert state.cumulative_retirements == {}

    def test_primary_energy_capacities_default(self):
        state = SimulationState(year=2030, base_year=2025, units_config={})
        assert "storage" in state.primary_energy_capacities
        assert "transport" in state.primary_energy_capacities


# ---------------------------------------------------------------------------
# Tests: YearResults dataclass
# ---------------------------------------------------------------------------

class TestYearResults:
    def test_basic_creation(self):
        yr = YearResults(year=2025, objective=1e6, solve_time=10.0, feasible=True)
        assert yr.year == 2025
        assert yr.objective == 1e6
        assert yr.feasible is True
        assert yr.gen_output is None

    def test_defaults_are_zero(self):
        yr = YearResults(year=2025, objective=0, solve_time=0, feasible=False)
        assert yr.emissions == 0.0
        assert yr.re_penetration == 0.0
        assert yr.load_shed == 0.0
        assert yr.total_generation == 0.0
        assert yr.total_demand == 0.0

    def test_investments_retirements_dicts(self):
        yr = YearResults(year=2025, objective=0, solve_time=0, feasible=True)
        yr.investments = {"gen_investment_power_0_0": 100.0}
        yr.retirements = {"gen_0": 0.5}
        assert yr.investments["gen_investment_power_0_0"] == 100.0

    def test_cost_breakdown_default_none(self):
        yr = YearResults(year=2025, objective=0, solve_time=0, feasible=True)
        assert yr.cost_breakdown is None

    def test_cost_breakdown_with_dict(self):
        cb = {"fuel_cost": 50000.0, "co2_emission_cost": 8000.0, "total": 58000.0}
        yr = YearResults(
            year=2025, objective=58000.0, solve_time=5.0, feasible=True,
            cost_breakdown=cb,
        )
        assert yr.cost_breakdown is not None
        assert yr.cost_breakdown["fuel_cost"] == 50000.0
        assert yr.cost_breakdown["total"] == 58000.0


# ---------------------------------------------------------------------------
# Tests: HDF5 cost_breakdown export
# ---------------------------------------------------------------------------


class TestCostBreakdownHDF5:
    """Tests for cost_breakdown export to HDF5."""

    def test_cost_breakdown_written_to_hdf5(self, tmp_path):
        """Verify cost_breakdown is written as /cost_breakdown/year_YYYY/ group."""
        import h5py

        h5_path = tmp_path / "test_results.h5"
        cb = {
            "fuel_cost": 50000.0,
            "fixed_om_cost": 10000.0,
            "maintenance_cost": 5000.0,
            "startup_cost": 2000.0,
            "co2_emission_cost": 8000.0,
            "total": 75000.0,
        }

        with h5py.File(h5_path, "w") as f:
            f.create_group("cost_breakdown")
            year_key = "year_2025"
            yk = f["cost_breakdown"].create_group(year_key)
            for cost_name, cost_val in cb.items():
                yk.attrs[cost_name] = float(cost_val)

        with h5py.File(h5_path, "r") as f:
            assert "cost_breakdown" in f
            assert "year_2025" in f["cost_breakdown"]
            attrs = dict(f["cost_breakdown/year_2025"].attrs)
            assert attrs["fuel_cost"] == 50000.0
            assert attrs["total"] == 75000.0
            assert len(attrs) == 6

    def test_multiple_years_cost_breakdown(self, tmp_path):
        """Verify multiple years can be stored."""
        import h5py

        h5_path = tmp_path / "test_results.h5"
        with h5py.File(h5_path, "w") as f:
            cbd = f.create_group("cost_breakdown")
            for year in [2025, 2026, 2027]:
                yk = cbd.create_group(f"year_{year}")
                yk.attrs["fuel_cost"] = float(year * 100)
                yk.attrs["total"] = float(year * 100)

        with h5py.File(h5_path, "r") as f:
            assert len(f["cost_breakdown"]) == 3
            assert f["cost_breakdown/year_2026"].attrs["fuel_cost"] == 202600.0

    def test_cost_breakdown_not_written_when_none(self, tmp_path):
        """If cost_breakdown is None, no group should be created."""
        import h5py

        h5_path = tmp_path / "test_results.h5"
        yr = YearResults(year=2025, objective=1e6, solve_time=5.0, feasible=True)
        assert yr.cost_breakdown is None

        with h5py.File(h5_path, "w") as f:
            if yr.cost_breakdown:
                f.create_group("cost_breakdown")

        with h5py.File(h5_path, "r") as f:
            assert "cost_breakdown" not in f


# ---------------------------------------------------------------------------
# Tests: Orchestrator.__init__
# ---------------------------------------------------------------------------

class TestOrchestratorInit:
    def test_basic_init(self, tmp_path):
        cfg = _make_esfex_config()
        orch = Orchestrator(cfg, output_dir=tmp_path / "results")
        assert orch.config is cfg
        assert orch.system_name == "test_sys"
        assert orch.state is None
        assert orch.results == []

    def test_output_dir_created(self, tmp_path):
        out = tmp_path / "deep" / "nested" / "output"
        _ = Orchestrator(_make_esfex_config(), output_dir=out)
        assert out.exists()

    def test_default_output_dir(self):
        """When output_dir is None the default ./results is used."""
        cfg = _make_esfex_config()
        orch = Orchestrator(cfg, output_dir=None)
        assert orch.output_dir == Path("./results")

    def test_config_path_stored(self, tmp_path):
        cfg = _make_esfex_config()
        cp = tmp_path / "my_config.yaml"
        orch = Orchestrator(cfg, output_dir=tmp_path, config_path=cp)
        assert orch.config_path == cp

    def test_config_path_as_str(self, tmp_path):
        """A str config_path works like a Path (it used to raise
        AttributeError on ``config_path.parent``)."""
        cfg = _make_esfex_config()
        cp = tmp_path / "my_config.yaml"
        orch = Orchestrator(cfg, output_dir=str(tmp_path), config_path=str(cp))
        assert orch.config_path == cp

    def test_simulation_mode_logged(self, tmp_path, caplog):
        cfg = _make_esfex_config()
        with caplog.at_level(logging.DEBUG, logger="esfex.runner"):
            _ = Orchestrator(cfg, output_dir=tmp_path)
        assert any("development" in r.message for r in caplog.records)

    def test_solver_name_logged(self, tmp_path, caplog):
        cfg = _make_esfex_config()
        with caplog.at_level(logging.DEBUG, logger="esfex.runner"):
            _ = Orchestrator(cfg, output_dir=tmp_path)
        assert any("highs" in r.message.lower() for r in caplog.records)

    def test_primary_system_reference(self, tmp_path):
        sys_cfg = _make_system_config(name="my_system")
        cfg = _make_esfex_config(system_config=sys_cfg)
        orch = Orchestrator(cfg, output_dir=tmp_path)
        assert orch.primary_system.name == "my_system"
        assert orch.system_name == "my_system"

    def test_plugin_manager_initialized(self, tmp_path):
        """Orchestrator.__init__ initializes the plugin manager."""
        cfg = _make_esfex_config()
        orch = Orchestrator(cfg, output_dir=tmp_path)
        assert hasattr(orch, "_pm")
        assert orch._pm is not None

    def test_plugin_manager_load_all_called(self, tmp_path):
        """Orchestrator.__init__ calls pm.load_all() on the plugin manager."""
        cfg = _make_esfex_config()
        with patch("esfex.plugins.get_plugin_manager") as mock_get_pm:
            mock_pm = MagicMock()
            mock_pm.apply_config.return_value = []  # no invalid plugin sections
            mock_get_pm.return_value = mock_pm
            _ = Orchestrator(cfg, output_dir=tmp_path)
            mock_pm.load_all.assert_called_once()
            _, kwargs = mock_pm.load_all.call_args
            assert kwargs.get("gui_mode") is False

    def test_plugin_manager_registers_julia_modules(self, tmp_path):
        """Orchestrator.__init__ calls pm.register_julia_modules()."""
        cfg = _make_esfex_config()
        with patch("esfex.plugins.get_plugin_manager") as mock_get_pm:
            mock_pm = MagicMock()
            mock_pm.apply_config.return_value = []  # no invalid plugin sections
            mock_get_pm.return_value = mock_pm
            _ = Orchestrator(cfg, output_dir=tmp_path)
            mock_pm.register_julia_modules.assert_called_once()


# ---------------------------------------------------------------------------
# Tests: _extract_year_demand
# ---------------------------------------------------------------------------

class TestExtractYearDemand:
    def _make_orch(self, tmp_path):
        return _create_orchestrator(tmp_path=tmp_path)

    def test_first_year(self, tmp_path):
        orch = self._make_orch(tmp_path)
        full = np.arange(HOURS_STD_YEAR * 3 * 2).reshape(HOURS_STD_YEAR * 3, 2).astype(float)
        year0 = orch._extract_year_demand(full, year_idx=0, hours_per_year=HOURS_STD_YEAR)
        assert year0.shape == (HOURS_STD_YEAR, 2)
        np.testing.assert_array_equal(year0, full[:HOURS_STD_YEAR, :])

    def test_second_year(self, tmp_path):
        orch = self._make_orch(tmp_path)
        full = np.ones((HOURS_STD_YEAR * 3, 2))
        full[HOURS_STD_YEAR:HOURS_STD_YEAR * 2, :] = 2.0
        year1 = orch._extract_year_demand(full, year_idx=1, hours_per_year=HOURS_STD_YEAR)
        np.testing.assert_array_equal(year1, np.full((HOURS_STD_YEAR, 2), 2.0))

    def test_out_of_range_falls_back_to_first_year(self, tmp_path):
        orch = self._make_orch(tmp_path)
        full = np.ones((HOURS_STD_YEAR, 2))
        result = orch._extract_year_demand(full, year_idx=5, hours_per_year=HOURS_STD_YEAR)
        np.testing.assert_array_equal(result, full[:HOURS_STD_YEAR, :])

    def test_custom_hours_per_year(self, tmp_path):
        orch = self._make_orch(tmp_path)
        hours = 100
        full = np.arange(300 * 2).reshape(300, 2).astype(float)
        year1 = orch._extract_year_demand(full, year_idx=1, hours_per_year=hours)
        np.testing.assert_array_equal(year1, full[100:200, :])

    def test_partial_last_year(self, tmp_path):
        """When the last year has fewer hours than hours_per_year."""
        orch = self._make_orch(tmp_path)
        total_hours = HOURS_STD_YEAR + 100
        full = np.ones((total_hours, 2))
        year1 = orch._extract_year_demand(full, year_idx=1, hours_per_year=HOURS_STD_YEAR)
        assert year1.shape == (100, 2)


# ---------------------------------------------------------------------------
# Tests: _calculate_initial_re_penetration
# ---------------------------------------------------------------------------

class TestCalculateInitialREPenetration:
    def _make_orch_with_cache(self, tmp_path, generators, availability_cache=None):
        sys_cfg = _make_system_config(num_nodes=2, generators=generators)
        cfg = _make_esfex_config(system_config=sys_cfg)
        orch = Orchestrator(cfg, output_dir=tmp_path)
        # _merge_systems prefixes generator keys with "<sys_name>__"; the
        # availability cache the orchestrator consults uses those prefixed keys,
        # so translate the caller's plain-key cache to the merged form.
        translated = {f"{sys_cfg.name}__{k}": v
                      for k, v in (availability_cache or {}).items()}
        orch._availability_cache = translated
        return orch

    def test_zero_demand_returns_zero(self, tmp_path):
        gens = {"solar": _make_generator("Solar", "Renewable", "Sun", [50.0, 80.0])}
        orch = self._make_orch_with_cache(tmp_path, gens)
        demand = np.zeros((100, 2))
        result = orch._calculate_initial_re_penetration(demand)
        assert result == 0.0

    def test_all_renewable_with_perfect_availability(self, tmp_path):
        gens = {"solar": _make_generator(
            "Solar", "Renewable", "Sun", [100.0, 100.0],
            availability_file="solar.csv",
        )}
        avail = np.ones((8760, 2))
        orch = self._make_orch_with_cache(tmp_path, gens, {"solar": avail})
        # Demand: 200 MW constant for 8760 hours = 1,752,000 MWh
        demand = np.full((8760, 2), 100.0)  # 100 MW per node
        result = orch._calculate_initial_re_penetration(demand)
        # RE energy = 100*8760 + 100*8760 = 1,752,000 MWh = total demand
        assert abs(result - 1.0) < 0.01

    def test_no_renewable_generators(self, tmp_path):
        gens = {"gas": _make_generator("Gas", "Non-renewable", "Gas", [200.0, 100.0])}
        orch = self._make_orch_with_cache(tmp_path, gens)
        demand = np.full((8760, 2), 100.0)
        result = orch._calculate_initial_re_penetration(demand)
        assert result == 0.0

    def test_partial_availability(self, tmp_path):
        gens = {"wind": _make_generator(
            "Wind", "Renewable", "Wind", [100.0, 100.0],
            availability_file="wind.csv",
        )}
        avail = np.full((8760, 2), 0.3)  # 30% capacity factor
        orch = self._make_orch_with_cache(tmp_path, gens, {"wind": avail})
        demand = np.full((8760, 2), 100.0)
        result = orch._calculate_initial_re_penetration(demand)
        # RE energy = 2 * 100 * 8760 * 0.3 = 525,600
        # Demand = 2 * 100 * 8760 = 1,752,000
        expected = 0.3
        assert abs(result - expected) < 0.01

    def test_zero_rated_power_skipped(self, tmp_path):
        gens = {"solar": _make_generator("Solar", "Renewable", "Sun", [0.0, 0.0])}
        avail = np.ones((8760, 2))
        orch = self._make_orch_with_cache(tmp_path, gens, {"solar": avail})
        demand = np.full((8760, 2), 100.0)
        result = orch._calculate_initial_re_penetration(demand)
        assert result == 0.0

    def test_clamped_to_one(self, tmp_path):
        """RE penetration cannot exceed 1.0."""
        gens = {"solar": _make_generator(
            "Solar", "Renewable", "Sun", [500.0, 500.0],
            availability_file="solar.csv",
        )}
        avail = np.ones((8760, 2))
        orch = self._make_orch_with_cache(tmp_path, gens, {"solar": avail})
        # Very low demand
        demand = np.full((8760, 2), 10.0)
        result = orch._calculate_initial_re_penetration(demand)
        assert result == 1.0

    def test_mixed_generators(self, tmp_path):
        gens = {
            "gas": _make_generator("Gas", "Non-renewable", "Gas", [200.0, 100.0]),
            "solar": _make_generator(
                "Solar", "Renewable", "Sun", [50.0, 50.0],
                availability_file="solar.csv",
            ),
        }
        avail = np.full((8760, 2), 0.5)
        orch = self._make_orch_with_cache(tmp_path, gens, {"solar": avail})
        demand = np.full((8760, 2), 100.0)
        result = orch._calculate_initial_re_penetration(demand)
        # RE energy = 50*8760*0.5 + 50*8760*0.5 = 438000
        # Demand = 200*8760 = 1752000
        expected = 438000 / 1752000
        assert abs(result - expected) < 0.01

    def test_no_availability_profile_counts_full_capacity(self, tmp_path):
        """A renewable without a profile runs at capacity factor 1.0 in the
        dispatch, so it counts at full capacity here too (it used to count 0)."""
        gens = {"solar": _make_generator("Solar", "Renewable", "Sun", [50.0, 80.0])}
        orch = self._make_orch_with_cache(tmp_path, gens, {})
        demand = np.full((100, 2), 100.0)
        result = orch._calculate_initial_re_penetration(demand)
        assert result == pytest.approx((50.0 + 80.0) / 200.0)


# ---------------------------------------------------------------------------
# Tests: _build_ev_config
# ---------------------------------------------------------------------------

class TestBuildEvConfig:
    def _make_orch_with_ev(self, tmp_path):
        """Build orchestrator with EV configuration."""
        sys_cfg = _make_system_config(num_nodes=2)
        cfg = _make_esfex_config(system_config=sys_cfg)
        orch = Orchestrator(cfg, output_dir=tmp_path)
        orch._num_nodes = 2
        return orch

    def test_returns_none_when_no_ev_categories(self, tmp_path):
        orch = self._make_orch_with_ev(tmp_path)
        orch._ev_charging_profiles = None
        result = orch._build_ev_config(year_idx=0, window_start_hour=0, window_hours=24)
        assert result is None

    def test_returns_none_when_no_charging_profiles(self, tmp_path):
        orch = self._make_orch_with_ev(tmp_path)
        # Even if categories exist, if profiles are None it returns None
        orch.primary_system.ev_categories = {}
        orch._ev_charging_profiles = None
        result = orch._build_ev_config(year_idx=0, window_start_hour=0, window_hours=24)
        assert result is None

    def test_driving_consumption_keeps_profile_units(self, tmp_path):
        """generate_ev_profiles returns MW; the driving consumption handed to
        Julia (MWh per hour) must be that same number, not 1/1000 of it."""
        import pandas as pd

        from esfex.config.schema import EVCategoryConfig
        orch = self._make_orch_with_ev(tmp_path)
        orch.primary_system.ev_categories = {"car": EVCategoryConfig(
            battery_capacity=60.0, charging_power=7.0, v2g_power=7.0,
            v2g_participation=0.2, efficiency_charge=0.9,
            efficiency_discharge=0.9, min_soc=0.2)}
        orch.primary_system.ev_quantity = {"car": [1000, 0]}
        mw = [2.5] * 24
        orch._ev_charging_profiles = pd.DataFrame(
            {"Node_1_car": mw, "Node_2_car": [0.0] * 24})
        orch._v2g_availability_profiles = None
        result = orch._build_ev_config(year_idx=0, window_start_hour=0, window_hours=24)
        assert result["driving_consumption_profile"][:, 0].tolist() == mw

    def test_profiles_are_averaged_to_the_time_step(self, tmp_path):
        """Julia reads the EV profiles by time step; at 6 h steps a 24 h
        window has 4 rows (the mean of each 6 h), not the first 4 hours."""
        import pandas as pd

        from esfex.config.schema import EVCategoryConfig
        orch = self._make_orch_with_ev(tmp_path)
        orch.primary_system.ev_categories = {"car": EVCategoryConfig(
            battery_capacity=60.0, charging_power=7.0, v2g_power=7.0,
            v2g_participation=0.2, efficiency_charge=0.9,
            efficiency_discharge=0.9, min_soc=0.2)}
        orch.primary_system.ev_quantity = {"car": [1000, 0]}
        mw = [float(h) for h in range(24)]
        orch._ev_charging_profiles = pd.DataFrame(
            {"Node_1_car": mw, "Node_2_car": [0.0] * 24})
        orch._v2g_availability_profiles = None
        result = orch._build_ev_config(year_idx=0, window_start_hour=0, window_hours=24,
                                       resolution_hours=6)
        assert result["driving_consumption_profile"][:, 0].tolist() == [2.5, 8.5, 14.5, 20.5]
        assert result["availability_profile"].shape == (4, 2)

    def test_initial_soc_comes_from_ev_initial_soc(self, tmp_path):
        """EV_initial_soc (fraction per node) was ignored: every window started
        at 80 %. Nodes without a value keep 80 %."""
        import pandas as pd

        from esfex.config.schema import EVCategoryConfig
        orch = self._make_orch_with_ev(tmp_path)
        orch.primary_system.ev_categories = {"car": EVCategoryConfig(
            battery_capacity=60.0, charging_power=7.0, v2g_power=7.0,
            v2g_participation=0.2, efficiency_charge=0.9,
            efficiency_discharge=0.9, min_soc=0.2)}
        orch.primary_system.ev_quantity = {"car": [1000, 0]}
        orch.primary_system.ev_initial_soc = [0.5]
        orch._ev_charging_profiles = pd.DataFrame({"Node_1_car": [1.0] * 24, "Node_2_car": [0.0] * 24})
        orch._v2g_availability_profiles = None
        result = orch._build_ev_config(year_idx=0, window_start_hour=0, window_hours=24)
        assert result["initial_soc_fraction"] == [0.5, 0.8]

    def test_warns_once_when_ev_loss_below_loss_of_load(self, tmp_path, caplog):
        import pandas as pd

        from esfex.config.schema import EVCategoryConfig
        orch = self._make_orch_with_ev(tmp_path)
        orch.primary_system.ev_categories = {"car": EVCategoryConfig(
            battery_capacity=60.0, charging_power=7.0, v2g_power=7.0,
            v2g_participation=0.2, efficiency_charge=0.9,
            efficiency_discharge=0.9, min_soc=0.2)}
        orch.primary_system.ev_quantity = {"car": [1000, 0]}
        orch._ev_charging_profiles = pd.DataFrame(
            {"Node_1_car": [1.0] * 24, "Node_2_car": [0.0] * 24})
        orch._v2g_availability_profiles = None

        with caplog.at_level(logging.WARNING, logger="esfex.runner"):
            result = orch._build_ev_config(0, 0, 24)
        assert result["loss_penalty"] == orch.primary_system.penalties.loss_of_load
        assert "below loss_of_load" not in caplog.text

        orch.primary_system.penalties.ev_loss = 10.0
        with caplog.at_level(logging.WARNING, logger="esfex.runner"):
            orch._build_ev_config(0, 0, 24)
            orch._build_ev_config(0, 24, 24)
        assert caplog.text.count("below loss_of_load") == 1

    def _two_category_orch(self, tmp_path):
        import pandas as pd

        from esfex.config.schema import EVCategoryConfig
        orch = self._make_orch_with_ev(tmp_path)
        cat = dict(v2g_participation=0.2, efficiency_charge=0.9,
                   efficiency_discharge=0.9, min_soc=0.2)
        orch.primary_system.ev_categories = {
            "car": EVCategoryConfig(battery_capacity=60.0, charging_power=7.0,
                                    v2g_power=7.0, **cat),
            "bus": EVCategoryConfig(battery_capacity=300.0, charging_power=150.0,
                                    v2g_power=100.0, **cat),
        }
        orch.primary_system.ev_quantity = {"car": [1000, 0], "bus": [10, 0]}
        orch._ev_years = (2025, 2050)
        hours = 2 * HOURS_STD_YEAR
        orch._ev_charging_profiles = pd.DataFrame(
            {c: np.full(hours, 1.0) for c in
             ("Node_1_car", "Node_2_car", "Node_1_bus", "Node_2_bus")})
        orch._v2g_availability_profiles = pd.DataFrame(
            {"Node_1_car": np.full(hours, 3.0), "Node_2_car": np.zeros(hours),
             "Node_1_bus": np.full(hours, 0.5), "Node_2_bus": np.zeros(hours)})
        return orch

    def test_fleet_follows_s_curve(self, tmp_path):
        """Fleet limits must grow with the same S-curve as the consumption
        profiles, not stay at the base-year quantities."""
        from esfex.models.ev import fleet_growth_factor
        orch = self._two_category_orch(tmp_path)
        cats = orch.primary_system.ev_categories
        r1 = orch._build_ev_config(year_idx=1, window_start_hour=0, window_hours=24)
        expected = (1000 * fleet_growth_factor(cats["car"].model_dump(), 2026, 2025, 2050)
                    + 10 * fleet_growth_factor(cats["bus"].model_dump(), 2026, 2025, 2050))
        assert r1["num_vehicles"][0] == pytest.approx(expected)
        assert r1["num_vehicles"][1] == 0.0

    def test_v2g_availability_reproduces_profile_mw(self, tmp_path):
        """Julia caps V2G at P_kW·N/1000·availability; that product must equal
        the available V2G power of the profiles (MW), with availability <= 1
        when the fleet is not fully offered."""
        orch = self._two_category_orch(tmp_path)
        r = orch._build_ev_config(year_idx=0, window_start_hour=0, window_hours=24)
        cap = (r["max_discharge_power_kw"] * r["num_vehicles"][0] / 1000.0
               * r["availability_profile"][:, 0])
        assert cap == pytest.approx(np.full(24, 3.5))
        assert np.all(r["availability_profile"][:, 0] <= 1.0)
        assert np.all(r["availability_profile"][:, 1] == 0.0)

    def test_fleet_parameters_are_weighted(self, tmp_path):
        """Total battery energy and charge power of the mixed fleet are kept
        (previously the first category's parameters stood in for all)."""
        orch = self._two_category_orch(tmp_path)
        r = orch._build_ev_config(year_idx=0, window_start_hour=0, window_hours=24)
        cats = orch.primary_system.ev_categories
        from esfex.models.ev import fleet_growth_factor
        n_car = 1000 * fleet_growth_factor(cats["car"].model_dump(), 2025, 2025, 2050)
        n_bus = 10 * fleet_growth_factor(cats["bus"].model_dump(), 2025, 2025, 2050)
        n = r["num_vehicles"][0]
        assert r["battery_capacity_kwh"] * n == pytest.approx(60 * n_car + 300 * n_bus)
        assert r["max_charge_power_kw"] * n == pytest.approx(7 * n_car + 150 * n_bus)


# ---------------------------------------------------------------------------
# Tests: _gather_units (via Orchestrator instance)
# ---------------------------------------------------------------------------

class TestGatherUnits:
    def test_generators_included(self, tmp_path):
        gens = {
            "gas": _make_generator("Gas", "Non-renewable", "Gas", [100.0, 50.0]),
            "solar": _make_generator("Solar", "Renewable", "Sun", [50.0, 80.0]),
        }
        sys_cfg = _make_system_config(generators=gens)
        cfg = _make_esfex_config(system_config=sys_cfg)
        orch = Orchestrator(cfg, output_dir=tmp_path)
        units = orch._gather_units()
        # _merge_systems prefixes keys with "<sys_name>__".
        assert "test_sys__gas" in units
        assert "test_sys__solar" in units
        assert units["test_sys__gas"]["_type"] == "generator"

    def test_batteries_included(self, tmp_path):
        from esfex.config.schema import BatteryConfig
        n = 2
        bat = BatteryConfig(
            name="Li-ion",
            life_time=[15] * n,
            initial_age=[0] * n,
            degradation_rate=[0.01] * n,
            decommissioning_cost=[500.0] * n,
            rated_power=[25.0] * n,
            min_power=[0.0] * n,
            min_up=[0] * n,
            min_down=[0] * n,
            ramp_up=[1.0] * n,
            ramp_down=[1.0] * n,
            eff_at_rated=[0.95] * n,
            eff_at_min=[0.90] * n,
            inertia=[0.0] * n,
            start_up_cost=[0.0] * n,
            fuel_cost=[0.0] * n,
            fixed_cost=[0.0] * n,
            maintenance_cost=[5.0] * n,
            invest_cost=[200000.0] * n,
            invest_cost_energy=[150000.0] * n,
            invest_max_power=[50.0] * n,
            invest_max_capacity=[100.0] * n,
            efficiency_charge=[0.95] * n,
            efficiency_discharge=[0.95] * n,
            soc_initial=[0.5] * n,
            max_DoD=[0.9] * n,
            capacity=[50.0] * n,
            MaxChargePower=[25.0] * n,
            MaxDischargePower=[25.0] * n,
        )
        sys_cfg = _make_system_config(batteries={"li_ion": bat})
        cfg = _make_esfex_config(system_config=sys_cfg)
        orch = Orchestrator(cfg, output_dir=tmp_path)
        units = orch._gather_units()
        assert "test_sys__li_ion" in units
        assert units["test_sys__li_ion"]["_type"] == "battery"

    def test_empty_system(self, tmp_path):
        sys_cfg = _make_system_config(generators={}, batteries={})
        cfg = _make_esfex_config(system_config=sys_cfg)
        orch = Orchestrator(cfg, output_dir=tmp_path)
        units = orch._gather_units()
        assert units == {}


# ---------------------------------------------------------------------------
# Tests: operational dispatch surfaces total-failure instead of faking success
# ---------------------------------------------------------------------------

class TestOperationalDispatchAllWindowsFail:
    """When every rolling-horizon window fails to solve, the year must raise
    (the outer loop re-raises) rather than exporting an empty result and
    logging 'completed: objective=$0'. Regression guard for a single-/few-
    window run (e.g. UC mode, one 24h window) whose only window failed because
    the requested solver could not be loaded — the old in-loop guard only
    fired at window >= 2 and let the single-window case through silently."""

    def _prime_state(self, orch):
        orch.state = SimulationState(year=2025, base_year=2025, units_config={})
        orch._sector_shares = {}
        orch._total_hours = 24
        orch._rooftop_generation = None
        orch._ev_charging_profiles = None
        orch._progress = None

    def test_zero_windows_solved_raises(self, tmp_path):
        orch = _create_orchestrator(tmp_path=tmp_path)
        self._prime_state(orch)
        num_nodes = 2
        demand = np.ones((num_nodes, 24), dtype=float) * 10.0
        with patch.object(orch, "_solve_window", return_value=None):
            with pytest.raises(RuntimeError, match="failed to solve"):
                orch._run_operational_dispatch(
                    year=2025, year_idx=0, num_years=1,
                    demand=demand, hours=24, num_nodes=num_nodes,
                )


class TestStateAfterAFailedWindow:
    """The next window starts from what is still known: the stocks. What
    described the step before the failed window is gone, and what has a date
    keeps it."""

    def test_keeps_stocks_and_drops_the_last_step(self):
        from esfex.runner import _state_after_failed_window
        state = {k: np.ones((1, 2)) for k in (
            "battery_soc", "reservoir_level", "gen_status_before", "gen_output_prev",
            "battery_charge_prev", "battery_discharge_prev")}
        state["pe_storage_levels"] = {"Diesel": [5.0, 3.0]}
        out = _state_after_failed_window(state, 42, 42, 24)
        assert set(out) == {"battery_soc", "reservoir_level", "pe_storage_levels"}
        assert "gen_output_prev" in state                      # not changed in place

    def test_fuel_in_transit_keeps_its_date(self):
        from esfex.runner import _state_after_failed_window
        arrivals = np.zeros((2, 60))
        arrivals[0, [0, 41, 42, 50]] = [1.0, 2.0, 4.0, 8.0]
        arrivals[1, 10] = 3.0
        state = {"pe_in_transit": {"Diesel": arrivals, "Gas": arrivals[:, :12]}}
        out = _state_after_failed_window(state, 0, 42, 24)["pe_in_transit"]
        # Due in the 42 failed steps: in the tank from the first one
        assert out["Diesel"].shape == (2, 18)
        assert out["Diesel"][0, 0] == 7.0 and out["Diesel"][0, 8] == 8.0
        assert out["Diesel"][1, 0] == 3.0
        assert out["Diesel"].sum() == arrivals.sum()
        assert out["Gas"].tolist() == [[1.0], [3.0]]
        assert arrivals[0, 0] == 1.0

    @pytest.mark.parametrize("period,kept", [(24, False), (168, True)])
    def test_quota_of_a_supply_period_goes_with_it(self, period, kept):
        from esfex.runner import _state_after_failed_window
        state = {"pe_period_quota": {"supply": {"Diesel": [1.0]}}}
        assert ("pe_period_quota" in _state_after_failed_window(state, 42, 42, period)) == kept

    def test_the_next_window_gets_it(self, tmp_path):
        orch = _create_orchestrator(tmp_path=tmp_path)
        orch.state = SimulationState(year=2025, base_year=2025, units_config={})
        orch._sector_shares, orch._total_hours = {}, 96
        orch._rooftop_generation = orch._ev_charging_profiles = orch._progress = None
        orch._bus_to_node = None
        given = {}

        def fake_solve(**kw):
            given[kw["window"]] = kw["boundary_conditions"]
            if kw["window"] == 1:
                return None
            return {"gen_output": np.ones((1, 2, kw["hours"])), "objective": 1.0,
                    "boundary_conditions": {"battery_soc": np.full((1, 2), 7.0),
                                            "gen_output_prev": np.ones((1, 2))}}

        with patch.object(orch, "_solve_window", side_effect=fake_solve), \
                patch.object(orch, "_compute_derived_metrics"):
            orch._run_operational_dispatch(year=2025, year_idx=0, num_years=1,
                                           demand=np.ones((2, 96)), hours=96, num_nodes=2)
        assert "gen_output_prev" in given[1] and "gen_output_prev" not in given[2]
        assert given[2]["battery_soc"][0, 0] == 7.0


def test_average_price_skips_steps_without_one():
    from esfex.runner import _average_price
    energy, prices = np.array([1.0, 3.0, 5.0]), np.array([10.0, 20.0, np.nan])
    assert _average_price(energy, prices) == pytest.approx(17.5)
    assert np.isnan(_average_price(energy, np.full(3, np.nan)))


class TestFailedWindowKeepsTheTimeAxis:
    """A window that fails to solve leaves its steps in the year's hourly
    results as NaN (the later steps stay at their own time), the year's
    totals sum the solved windows, and the year records which windows failed
    and how many steps the totals cover."""

    def _run(self, tmp_path, fail):
        orch = _create_orchestrator(tmp_path=tmp_path)
        orch.state = SimulationState(year=2025, base_year=2025, units_config={})
        orch._sector_shares = {}
        orch._total_hours = 96
        orch._rooftop_generation = None
        orch._ev_charging_profiles = None
        orch._progress = None
        orch._bus_to_node = None
        windows = []

        def fake_solve(**kw):
            w, n, keep = kw["window"], kw["hours"], kw["keep_hours"]
            windows.append((kw["start_hour"], keep))
            if w in fail:
                return None
            t = kw["start_hour"] + np.arange(n, dtype=float)
            return {"gen_output": np.broadcast_to(t, (1, 2, n)).copy(),
                    "power_flow": {(0, 1): t.copy()},
                    "objective": 100.0, "total_generation": 10.0,
                    "load_shed_total": 1.0, "boundary_conditions": {}}

        with patch.object(orch, "_solve_window", side_effect=fake_solve), \
                patch.object(orch, "_compute_derived_metrics"):
            res = orch._run_operational_dispatch(
                year=2025, year_idx=0, num_years=1,
                demand=np.ones((2, 96)), hours=96, num_nodes=2,
            )
        return res, windows

    def test_failed_window_steps_are_nan_in_place(self, tmp_path):
        res, windows = self._run(tmp_path, fail={1})
        assert len(windows) == 3
        (s1, k1) = windows[1]
        assert res.gen_output.shape == (1, 2, 96)
        gen = res.gen_output[0, 0]
        assert np.isnan(gen[s1:s1 + k1]).all()
        solved = np.ones(96, dtype=bool)
        solved[s1:s1 + k1] = False
        # Every solved step holds its own hour of the year
        assert np.array_equal(gen[solved], np.arange(96.0)[solved])
        flow = res.power_flow[(0, 1)]
        assert flow.shape == (96,) and np.isnan(flow[~solved]).all()
        assert res.feasible is False
        assert res.failed_windows == [2]
        assert res.dispatched_steps == 96 - k1 and res.year_steps == 96
        assert np.array_equal(res.dispatched_mask, solved)
        # The totals sum the two solved windows
        assert res.objective == 200.0
        assert res.load_shed == 2.0

    def test_all_windows_solved_record_none_failed(self, tmp_path):
        res, _ = self._run(tmp_path, fail=set())
        assert res.failed_windows == [] and res.dispatched_mask is None
        assert res.dispatched_steps == res.year_steps == 96
        assert not np.isnan(res.gen_output).any()


class TestWindowBoundaryState:
    """The next rolling-horizon window starts after the committed steps, so
    the state it inherits must be taken there, not at the end of the
    look-ahead (overlap) tail."""

    def test_state_taken_at_end_of_committed_steps(self, tmp_path):
        orch = _create_orchestrator(tmp_path=tmp_path)
        orch._availability_cache = {}
        orch.state = SimulationState(year=2025, base_year=2025, units_config={})
        orch._inflow_cache = {}
        orch._gen_names, orch._bat_names = [], []
        hours, keep = 6, 4
        soc = np.arange(hours + 1, dtype=float).reshape(1, 1, -1)   # level at step starts
        gen = np.arange(hours, dtype=float).reshape(1, 1, -1) * 10.0
        ps = MagicMock()
        ps.solve.return_value = 1
        ps.get_solution_values.return_value = {
            "bat_soc": soc, "gen_output": gen, "gen_status": np.ones((1, 1, hours)),
            "reservoir_level": soc * 2.0, "objective": 0.0, "status": "OPTIMAL",
        }
        with patch("esfex.runner.PowerSystemAdapter", return_value=ps):
            res = orch._solve_window(
                year=2025, window=0, demand=np.ones((hours, 2)), hours=hours,
                num_nodes=2, boundary_conditions={}, keep_hours=keep,
            )
        bc = res["boundary_conditions"]
        assert bc["battery_soc"].tolist() == [[4.0]]       # start of step 5 = end of step 4
        assert bc["reservoir_level"].tolist() == [[8.0]]
        assert bc["gen_output_prev"].tolist() == [[30.0]]  # output of step 4
        # Without keep_hours (single / last window) the end of the window is used.
        with patch("esfex.runner.PowerSystemAdapter", return_value=ps):
            res = orch._solve_window(
                year=2025, window=0, demand=np.ones((hours, 2)), hours=hours,
                num_nodes=2, boundary_conditions={},
            )
        assert res["boundary_conditions"]["battery_soc"].tolist() == [[6.0]]


class TestYearEndSocFloor:
    """The year's last window gets a floor at the year-start battery SOC, so
    the battery cannot end the year emptier than it started (the next year
    restarts from soc_initial)."""

    def _run(self, tmp_path, use_rolling):
        orch = _create_orchestrator(tmp_path=tmp_path)
        orch.config.temporal.use_rolling_horizon = use_rolling
        orch.state = SimulationState(year=2025, base_year=2025, units_config={})
        orch._sector_shares = {}
        orch._total_hours = 96
        orch._rooftop_generation = None
        orch._ev_charging_profiles = None
        orch._progress = None
        orch._bus_to_node = None
        calls = []

        def fake_solve(**kw):
            calls.append(kw["boundary_conditions"])
            soc = np.full((1, 1, kw["hours"] + 1), 7.0 + len(calls))
            return {"bat_soc": soc, "boundary_conditions": {"battery_soc": soc[..., -1]},
                    "objective": 0.0}

        with patch.object(orch, "_solve_window", side_effect=fake_solve), \
                patch.object(orch, "_compute_derived_metrics"):
            orch._run_operational_dispatch(
                year=2025, year_idx=0, num_years=1,
                demand=np.ones((2, 96)), hours=96, num_nodes=2,
            )
        return calls

    def test_only_last_window_gets_year_start_floor(self, tmp_path):
        calls = self._run(tmp_path, use_rolling=True)
        assert len(calls) == 3
        assert all("battery_soc_end_min" not in c for c in calls[:-1])
        assert calls[-1]["battery_soc_end_min"].tolist() == [[8.0]]  # window 1's start SOC
        assert not any(c.get("battery_soc_end_cyclic") for c in calls)

    def test_single_window_year_is_cyclic(self, tmp_path):
        calls = self._run(tmp_path, use_rolling=False)
        assert len(calls) == 1
        assert calls[0]["battery_soc_end_cyclic"] is True
        assert "battery_soc_end_min" not in calls[0]


class TestShortOverlapWarning:
    """Storage dispatch is myopic when the look-ahead is shorter than a day."""

    def _orch(self, tmp_path, batteries):
        orch = _create_orchestrator(tmp_path=tmp_path)
        orch.primary_system = MagicMock(
            batteries=batteries, battery_technologies={}, generators={})
        return orch

    def test_warns_once_with_storage(self, tmp_path, caplog):
        orch = self._orch(tmp_path, {"bess": MagicMock()})
        with caplog.at_level(logging.WARNING, logger="esfex.runner"):
            orch._warn_short_overlap(6)
            orch._warn_short_overlap(6)
        msgs = [r.message for r in caplog.records if "overlap is 6 h" in r.message]
        assert len(msgs) == 1

    def test_silent_without_storage(self, tmp_path, caplog):
        orch = self._orch(tmp_path, {})
        with caplog.at_level(logging.WARNING, logger="esfex.runner"):
            orch._warn_short_overlap(6)
        assert not any("overlap" in r.message for r in caplog.records)


class TestPerfectForesightMasterDemand:
    """The perfect-foresight master receives every year's demand already
    (multi-year file or tiled first year, plus the EV S-curve). It must not
    grow it again: the dispatch serves the file values unchanged."""

    def test_master_gets_no_extra_growth(self, tmp_path):
        orch = _create_orchestrator(tmp_path=tmp_path)
        orch._availability_cache = {}
        captured = {}

        def fake_adapter(**kwargs):
            captured.update(kwargs)
            raise RuntimeError("stop after construction")

        demand = np.ones((2 * HOURS_STD_YEAR, 2)) * 10.0
        with patch("esfex.runner.MasterProblemAdapter", side_effect=fake_adapter):
            orch._solve_master_problem(
                years_range=[2025, 2026], demand=demand[:HOURS_STD_YEAR],
                hours=HOURS_STD_YEAR, num_nodes=2, total_demand=demand,
            )
        assert captured["demand_growth"] == 0.0
        assert captured["demand"].shape[0] == 2 * HOURS_STD_YEAR


# ---------------------------------------------------------------------------
# Multi-system merge: bus_id namespacing (Grid Builder subsystems collide)
# ---------------------------------------------------------------------------

class TestMergeCarriesSystemSettings:
    """Any config with more than one node goes through _merge_systems. Fields
    it did not copy fell back to schema defaults, so converters, electrolyzers,
    fuel sources, custom constraints, interruptions and the frequency/reserve
    scalars silently vanished from every multi-node run."""

    def _system(self, name):
        from esfex.config.schema import (
            ACDCConverterConfig,
            BusConfig,
            ConstraintTerm,
            CustomConstraintConfig,
            ElectrolyzerConfig,
            OutageWindow,
            PrimaryEnergySourceConfig,
        )
        sys = _make_system_config(num_nodes=2, name=name)
        two = lambda v: [v, v]  # noqa: E731
        return sys.model_copy(update={
            "frequency_nominal": 60.0,
            "reserve_margin": 1.3,
            "buses": [BusConfig(bus_id="b0", parent_node=0),
                      BusConfig(bus_id="b1", parent_node=1)],
            "acdc_converters": [ACDCConverterConfig(
                name="hvdc", from_node=0, to_node=1, from_bus=0, to_bus=1)],
            "electrolyzers": {"pem": ElectrolyzerConfig(
                name="PEM", life_time=two(20), rated_power=[5.0, 0.0],
                ramp_up=two(1.0), ramp_down=two(1.0),
                eff_at_rated=two(0.7), eff_at_min=two(0.6), fixed_cost=two(0.0),
                variable_cost=two(0.0), invest_cost=two(0.0),
                invest_max_power=two(0.0))},
            "primary_energy_sources": {"Gas": PrimaryEnergySourceConfig(
                name="Gas", unit="MWh", max_availability=[100.0, 200.0],
                import_cost=two(30.0), storage_capacity=two(0.0),
                initial_storage_level=two(0.5),
                transport_cost=0.0, transport_losses=0.0)},
            "fuel_transport_distances": [[0.0, 40.0], [40.0, 0.0]],
            "custom_constraints": [CustomConstraintConfig(
                name="cap", sense="<=", rhs=10.0, terms=[
                    ConstraintTerm(variable="gen_output", index=["gas", "all"]),
                    ConstraintTerm(variable="load_shed", index=[2, "all"]),
                ])],
            "outage_schedule": [
                OutageWindow(element_type="generator", element_id="gas",
                             start_hour=0, end_hour=24),
                OutageWindow(element_type="line", element_id="l0",
                             start_hour=0, end_hour=24),
            ],
        })

    def test_single_multi_node_system_keeps_settings(self):
        cfg = _make_esfex_config(self._system("Solo"))
        master, op, _ = Orchestrator._merge_systems(cfg)
        for merged in (master, op):
            assert merged.frequency_nominal == 60.0
            assert merged.reserve_margin == 1.3
            assert [c.name for c in merged.acdc_converters] == ["hvdc"]
            assert list(merged.electrolyzers) == ["Solo__pem"]
            assert merged.primary_energy_sources["Gas"].max_availability == [100.0, 200.0]
            assert merged.fuel_transport_distances == [[0.0, 40.0], [40.0, 0.0]]
        # Names follow the merged generator keys so the resolver finds them.
        terms = op.custom_constraints[0].terms
        assert terms[0].index == ["Solo__gas", "all"]
        assert "Solo__gas" in op.generators
        assert terms[1].index == [2, "all"]
        outages = {o.element_type: o.element_id for o in op.outage_schedule}
        assert outages == {"generator": "Solo__gas", "line": "l0"}

    def test_two_systems_shift_indices(self):
        cfg = ESFEXConfig(
            meta_network=MetaNetworkConfig(systems=["A", "B"]),
            systems={"A": self._system("A"), "B": self._system("B")},
        )
        _, op, offsets = Orchestrator._merge_systems(cfg)
        assert offsets == {"A": 0, "B": 2}
        b_conv = op.acdc_converters[1]
        assert (b_conv.from_node, b_conv.to_node) == (2, 3)
        assert (b_conv.from_bus, b_conv.to_bus) == (2, 3)
        assert op.electrolyzers["B__pem"].rated_power == [0.0, 0.0, 5.0, 0.0]
        assert op.primary_energy_sources["Gas"].max_availability == [100.0, 200.0, 100.0, 200.0]
        assert op.fuel_transport_distances[2][3] == 40.0
        assert op.fuel_transport_distances[0][2] == 0.0
        b_cc = op.custom_constraints[1]
        assert b_cc.name == "B__cap"
        assert b_cc.terms[0].index == ["B__gas", "all"]
        assert b_cc.terms[1].index == [4, "all"]  # bus 2 of B → global bus 4

    def test_zones_on_multi_node_are_kept(self):
        from esfex.config.schema import DevelopmentZoneConfig, GeoCoordinate
        zone = DevelopmentZoneConfig(name="z", technology="Solar", polygon=[
            GeoCoordinate(latitude=0.0, longitude=0.0),
            GeoCoordinate(latitude=0.0, longitude=1.0),
            GeoCoordinate(latitude=1.0, longitude=0.0)])
        sys = _make_system_config(num_nodes=2, name="Z").model_copy(
            update={"development_zones": [zone]})
        master, operational, _ = Orchestrator._merge_systems(_make_esfex_config(sys))
        assert [z.name for z in master.development_zones] == ["z"]
        assert [z.name for z in operational.development_zones] == ["z"]


class TestMergeBusIdNamespacing:
    """Subsystems built independently by the Grid Builder share a bus_id
    namespace (both may have 'bus_5'). Merging them into one SystemConfig
    requires globally unique bus_ids — otherwise pydantic rejects the merged
    config with 'Duplicate bus_id'. bus_id string references (generator
    bus_id_per_node) must be namespaced consistently so they still resolve."""

    def _system_with_buses(self, name):
        from esfex.config.schema import BusConfig
        gen = _make_generator("Coal", "Non-renewable", "Coal", [200.0, 0.0])
        # Colliding ids across systems: both use 'bus_5' / 'bus_6'.
        gen = gen.model_copy(update={"bus_id_per_node": {0: "bus_5"}})
        sys = _make_system_config(num_nodes=2, generators={"coal": gen}, name=name)
        buses = [
            BusConfig(bus_id="bus_5", parent_node=0, voltage_kv=220.0),
            BusConfig(bus_id="bus_6", parent_node=1, voltage_kv=220.0),
        ]
        return sys.model_copy(update={"buses": buses})

    def test_colliding_bus_ids_are_namespaced_on_merge(self):
        from esfex.config.schema import ESFEXConfig, MetaNetworkConfig
        sa = self._system_with_buses("Alpha")
        sb = self._system_with_buses("Beta")
        cfg = ESFEXConfig(
            meta_network=MetaNetworkConfig(systems=["Alpha", "Beta"]),
            systems={"Alpha": sa, "Beta": sb},
        )
        # Before the fix this raised pydantic "Duplicate bus_id 'bus_5'".
        _, operational, _ = Orchestrator._merge_systems(cfg)

        ids = [b.bus_id for b in operational.buses]
        assert len(ids) == len(set(ids)), f"duplicate bus_ids: {ids}"
        assert "Alpha__bus_5" in ids and "Beta__bus_5" in ids

        # Generator bus_id_per_node references still resolve to a real bus.
        bus_set = set(ids)
        for g in operational.generators.values():
            for bid in (getattr(g, "bus_id_per_node", None) or {}).values():
                assert bid in bus_set, f"orphaned bus ref {bid}"

    def test_single_system_keeps_original_bus_ids(self):
        # No collision possible with one system → don't rename.
        from esfex.config.schema import ESFEXConfig, MetaNetworkConfig
        sa = self._system_with_buses("Solo")
        cfg = ESFEXConfig(
            meta_network=MetaNetworkConfig(systems=["Solo"]),
            systems={"Solo": sa},
        )
        _, operational, _ = Orchestrator._merge_systems(cfg)
        ids = [b.bus_id for b in operational.buses]
        assert "bus_5" in ids and "Solo__bus_5" not in ids


# Fuel infrastructure is built by the master and handed to each year's
# dispatch: tests/test_master_fuel.py (#89).


# ---------------------------------------------------------------------------
# Tests: the master plans with the EV charging demand
# ---------------------------------------------------------------------------

def test_master_demand_includes_ev_charging(tmp_path, monkeypatch):
    """With EV optimization the dispatch serves EV charging itself, so the
    demand array leaves it out; the master, which has no EV model, planned
    without it."""
    import pandas as pd

    from esfex.config.schema import EVCategoryConfig, TemporalConfig
    from esfex.runner import Orchestrator

    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(8760, 50.0))
    sysc = _make_system_config(num_nodes=1).model_copy(update={
        "demand_path": str(demand),
        "ev_categories": {"car": EVCategoryConfig(
            battery_capacity=60.0, charging_power=7.0, v2g_power=7.0,
            v2g_participation=0.2, efficiency_charge=0.9,
            efficiency_discharge=0.9, min_soc=0.2)},
        "ev_quantity": {"car": [1000]}})
    cfg = _make_esfex_config(sysc, simulation_mode="development",
                             temporal=TemporalConfig(resolution_hours=1))
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")

    def fake_ev(self, num_nodes, total_hours, **kw):
        return (np.full((total_hours, num_nodes), 10.0),
                pd.DataFrame({"Node_1_car": np.full(total_hours, 10.0)}), pd.DataFrame())

    class Captured(Exception):
        pass

    seen = {}

    def fake_master(self, years_range, demand, hours, num_nodes, ev_demand=None, total_demand=None):
        seen["demand"] = demand
        seen["total"] = total_demand
        raise Captured

    monkeypatch.setattr(Orchestrator, "_generate_ev_demand", fake_ev)
    monkeypatch.setattr(Orchestrator, "_solve_master_problem", fake_master)
    with pytest.raises(Captured):
        orch.run(years=1)
    assert float(np.mean(seen["demand"])) == pytest.approx(60.0)
    assert float(np.mean(seen["total"])) == pytest.approx(60.0)


# ---------------------------------------------------------------------------
# Tests: a failed master stops the run with an error (round 36)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("failed", [None, (None, None, None, None)])
def test_master_failure_raises_run_aborted(tmp_path, monkeypatch, failed):
    """The run used to return ``[]`` when the master found no plan, so
    ``esfex run`` printed "Optimization completed successfully!" and exited 0."""
    from esfex.config.schema import TemporalConfig
    from esfex.runner import RunAbortedError

    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(8760, 50.0))
    sysc = _make_system_config(num_nodes=1).model_copy(
        update={"demand_path": str(demand)})
    cfg = _make_esfex_config(sysc, simulation_mode="development",
                             temporal=TemporalConfig(resolution_hours=1))
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    monkeypatch.setattr(Orchestrator, "_solve_master_problem",
                        lambda self, *a, **kw: failed)
    with pytest.raises(RunAbortedError, match="master problem"):
        orch.run(years=1)
    with pytest.raises(RunAbortedError):
        orch.run(years=1, master_only=True)
