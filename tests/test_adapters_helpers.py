"""
Tests for helper functions in esfex.bridge.adapters that do NOT require Julia.

Covers:
- _haversine_km: haversine distance calculation
- _pwl_segments_from_config / _pwl_tolerance_from_config: loss model mapping
  (dispatch, master problem and Benders)
- _RENEWABLE_FUELS: renewable fuel type set
"""

import math
import types

import pytest

from esfex.bridge.adapters import (
    _RENEWABLE_FUELS,
    PWL_LOSS_MAX_SEGMENTS,
    _haversine_km,
    _pwl_segments_from_config,
    _pwl_tolerance_from_config,
)
from esfex.config.schema import DCPowerFlowConfig


# ──────────────────────────────────────────────────────────────────────
# _haversine_km
# ──────────────────────────────────────────────────────────────────────


class TestHaversineKm:
    """Tests for _haversine_km(lat1, lng1, lat2, lng2)."""

    def test_same_point_returns_zero(self):
        """Distance from a point to itself is zero."""
        assert _haversine_km(40.0, -74.0, 40.0, -74.0) == 0.0

    def test_same_point_origin(self):
        """Distance from origin (0,0) to itself is zero."""
        assert _haversine_km(0.0, 0.0, 0.0, 0.0) == 0.0

    def test_new_york_to_london(self):
        """Known distance: New York (40.7128, -74.0060) to London (51.5074, -0.1278).

        Accepted reference: ~5570 km.
        """
        dist = _haversine_km(40.7128, -74.0060, 51.5074, -0.1278)
        assert dist == pytest.approx(5570, rel=0.02)

    def test_paris_to_berlin(self):
        """Known distance: Paris (48.8566, 2.3522) to Berlin (52.5200, 13.4050).

        Accepted reference: ~878 km.
        """
        dist = _haversine_km(48.8566, 2.3522, 52.5200, 13.4050)
        assert dist == pytest.approx(878, rel=0.02)

    def test_equator_one_degree_longitude(self):
        """One degree of longitude at the equator is ~111.2 km."""
        dist = _haversine_km(0.0, 0.0, 0.0, 1.0)
        assert dist == pytest.approx(111.2, rel=0.01)

    def test_one_degree_latitude(self):
        """One degree of latitude is ~111.2 km regardless of longitude."""
        dist = _haversine_km(0.0, 0.0, 1.0, 0.0)
        assert dist == pytest.approx(111.2, rel=0.01)

    def test_symmetry(self):
        """Distance(A, B) == Distance(B, A)."""
        d1 = _haversine_km(35.0, 139.0, -33.0, 151.0)
        d2 = _haversine_km(-33.0, 151.0, 35.0, 139.0)
        assert d1 == pytest.approx(d2)

    def test_antipodal_points(self):
        """Antipodal points (opposite sides of the Earth) are ~20015 km apart."""
        dist = _haversine_km(0.0, 0.0, 0.0, 180.0)
        assert dist == pytest.approx(20015, rel=0.01)

    def test_north_pole_to_south_pole(self):
        """North Pole to South Pole is ~20015 km (half circumference)."""
        dist = _haversine_km(90.0, 0.0, -90.0, 0.0)
        assert dist == pytest.approx(20015, rel=0.01)

    def test_short_distance(self):
        """Two nearby points should give a small distance."""
        # ~1 meter apart at equator (0.00001 degrees of longitude)
        dist = _haversine_km(0.0, 0.0, 0.0, 0.00001)
        assert dist < 0.01  # less than 10 meters

    def test_return_type_is_float(self):
        """Return type is always float."""
        result = _haversine_km(10.0, 20.0, 30.0, 40.0)
        assert isinstance(result, float)

    def test_uses_earth_radius_6371(self):
        """Verify the function uses Earth radius of 6371 km.

        Quarter-circle (0,0) to (90,0) should be pi/2 * 6371 ~ 10007.5 km.
        """
        dist = _haversine_km(0.0, 0.0, 90.0, 0.0)
        expected = math.pi / 2 * 6371.0
        assert dist == pytest.approx(expected, rel=1e-6)

    def test_negative_latitudes(self):
        """Southern hemisphere coordinates work correctly."""
        dist = _haversine_km(-33.8688, 151.2093, -37.8136, 144.9631)
        # Sydney to Melbourne: ~714 km
        assert dist == pytest.approx(714, rel=0.03)


# ──────────────────────────────────────────────────────────────────────
# _pwl_segments_from_config
# ──────────────────────────────────────────────────────────────────────


class TestPwlSegmentsFromConfig:
    """Tests for _pwl_segments_from_config(dc_config): the PWL segments of the
    dispatch, the master and Benders are placed by error tolerance, at most
    PWL_LOSS_MAX_SEGMENTS per line."""

    def test_pwl_mode_is_capped_by_tolerance_segments(self):
        cfg = types.SimpleNamespace(loss_model="pwl")
        assert _pwl_segments_from_config(cfg) == PWL_LOSS_MAX_SEGMENTS == 20

    def test_an_old_segment_count_is_ignored(self):
        """``pwl_loss_segments`` and ``pwl_loss_segments_master`` were removed:
        the segments follow the tolerance."""
        cfg = types.SimpleNamespace(loss_model="pwl", pwl_loss_segments=5,
                                    pwl_loss_segments_master=4)
        assert _pwl_segments_from_config(cfg) == PWL_LOSS_MAX_SEGMENTS

    def test_linear_mode(self):
        """Linear loss model returns -1."""
        cfg = types.SimpleNamespace(loss_model="linear")
        assert _pwl_segments_from_config(cfg) == -1

    def test_none_mode(self):
        """None (lossless) mode returns 0."""
        cfg = types.SimpleNamespace(loss_model="none")
        assert _pwl_segments_from_config(cfg) == 0

    def test_missing_loss_model_defaults_to_pwl(self):
        cfg = types.SimpleNamespace()
        assert _pwl_segments_from_config(cfg) == PWL_LOSS_MAX_SEGMENTS
        assert _pwl_segments_from_config(object()) == PWL_LOSS_MAX_SEGMENTS

    def test_unknown_mode_returns_zero(self):
        """Any unrecognized loss_model string falls to else branch (0)."""
        cfg = types.SimpleNamespace(loss_model="quadratic")
        assert _pwl_segments_from_config(cfg) == 0


class TestPwlToleranceFromConfig:
    def test_default_and_explicit(self):
        assert _pwl_tolerance_from_config(types.SimpleNamespace()) == 0.01
        assert _pwl_tolerance_from_config(DCPowerFlowConfig()) == 0.01
        cfg = types.SimpleNamespace(pwl_loss_tolerance_mw=0.5)
        assert _pwl_tolerance_from_config(cfg) == 0.5
        assert isinstance(_pwl_tolerance_from_config(cfg), float)

    def test_the_tolerance_must_be_positive(self):
        with pytest.raises(ValueError):
            DCPowerFlowConfig(pwl_loss_tolerance_mw=0.0)


# ──────────────────────────────────────────────────────────────────────
# _RENEWABLE_FUELS
# ──────────────────────────────────────────────────────────────────────


class TestRenewableFuels:
    """Tests for the _RENEWABLE_FUELS set."""

    def test_contains_sun(self):
        assert "Sun" in _RENEWABLE_FUELS

    def test_contains_wind(self):
        assert "Wind" in _RENEWABLE_FUELS

    def test_contains_water(self):
        assert "Water" in _RENEWABLE_FUELS

    def test_contains_otec(self):
        assert "OTEC" in _RENEWABLE_FUELS

    def test_contains_none_string(self):
        assert "None" in _RENEWABLE_FUELS

    def test_does_not_contain_coal(self):
        assert "Coal" not in _RENEWABLE_FUELS

    def test_does_not_contain_natural_gas(self):
        assert "Natural Gas" not in _RENEWABLE_FUELS

    def test_does_not_contain_hydrogen(self):
        assert "Hydrogen" not in _RENEWABLE_FUELS

    def test_does_not_contain_lowercase_sun(self):
        """Membership is case-sensitive."""
        assert "sun" not in _RENEWABLE_FUELS

    def test_is_a_set(self):
        assert isinstance(_RENEWABLE_FUELS, set)

    def test_has_five_members(self):
        assert len(_RENEWABLE_FUELS) == 5


# ──────────────────────────────────────────────────────────────────────
# _method_gated_drops — options of an LP method other than the selected one
# ──────────────────────────────────────────────────────────────────────


class TestMethodGatedDrops:
    @pytest.mark.parametrize("options", [
        {"solver_method": "choose"}, {"solver": "choose"}, {}])
    def test_choose_keeps_the_options_of_every_method(self, options):
        # HiGHS's own choice for the dispatch is the simplex: its options
        # were dropped unless the simplex was named
        from esfex.bridge.adapters import _method_gated_drops
        opts = {**options, "simplex_strategy": 1, "simplex_scale_strategy": 0,
                "simplex_iteration_limit": 1000, "run_crossover": "off",
                "pdlp_iteration_limit": 5, "presolve": "on"}
        assert _method_gated_drops(opts, "highs") == set()

    def test_a_method_keeps_only_its_own_options(self):
        from esfex.bridge.adapters import _method_gated_drops
        opts = {"pdlp_iteration_limit": 5, "simplex_strategy": 1,
                "ipm_optimality_tolerance": 1e-6}
        for method, kept in (("pdlp", "pdlp_iteration_limit"),
                             ("simplex", "simplex_strategy"),
                             ("hipo", "ipm_optimality_tolerance")):
            for key in ("solver", "solver_method"):
                assert _method_gated_drops({key: method, **opts}, "highs") == set(opts) - {kept}

    @pytest.mark.parametrize(
        "method", [None, "choose", "simplex", "ipm", "ipx", "hipo", "pdlp"])
    def test_feasibility_tolerances_reach_every_method(self, method):
        # HiGHS's IPX, HiPO and PDLP stop on them and every method's solution
        # is checked against them; as simplex options they were dropped
        from esfex.bridge.adapters import _method_gated_drops
        opts = {"primal_feasibility_tolerance": 1e-6,
                "dual_feasibility_tolerance": 1e-6}
        if method:
            opts["solver"] = method
        assert _method_gated_drops(opts, "highs") == set()

    def test_empty_options_no_drops(self):
        from esfex.bridge.adapters import _method_gated_drops
        assert _method_gated_drops({}, "highs") == set()


class TestMethodGatedDropsCommercialSolvers:
    """Gurobi accepts every parameter whatever the algorithm. A saved Cuba
    config (``Method: -1, Crossover: -1, BarConvTol: 1e-8``) had Crossover and
    BarConvTol dropped ("not currently selected"), and so had a config with
    barrier selected (``Method: 2``): the Studio saves combos as their integer
    value, which never matched the gate's labels."""

    def test_auto_method_keeps_barrier_options(self):
        from esfex.bridge.adapters import _method_gated_drops
        opts = {"Method": -1, "Crossover": 0, "BarConvTol": 1e-8,
                "IterationLimit": 1000}
        assert _method_gated_drops(opts, "gurobi") == set()

    def test_barrier_saved_as_integer_keeps_crossover(self):
        from esfex.bridge.adapters import _method_gated_drops
        drops = _method_gated_drops({"Method": 2, "Crossover": 0, "BarConvTol": 1e-9,
                                     "IterationLimit": 1000}, "gurobi")
        assert "Crossover" not in drops and "BarConvTol" not in drops
        assert "IterationLimit" in drops  # simplex iterations, barrier selected

    def test_simplex_drops_barrier_options(self):
        from esfex.bridge.adapters import _method_gated_drops
        for method in (0, 1, "dual_simplex"):
            drops = _method_gated_drops({"Method": method, "Crossover": 0,
                                         "BarConvTol": 1e-9}, "gurobi")
            assert {"Crossover", "BarConvTol"} <= drops

    def test_cplex_auto_keeps_tolerances(self):
        from esfex.bridge.adapters import _method_gated_drops
        opts = {"CPXPARAM_LPMethod": 0, "CPXPARAM_Barrier_ConvergeTol": 1e-9,
                "CPXPARAM_Simplex_Tolerances_Feasibility": 1e-7}
        assert _method_gated_drops(opts, "cplex") == set()
        opts["CPXPARAM_LPMethod"] = 1  # primal simplex
        assert _method_gated_drops(opts, "cplex") == {
            "CPXPARAM_Barrier_ConvergeTol", "barrier_conv_tol"}


class TestHighsOptionTable:
    """The names and values of the table are those of HiGHS."""

    @pytest.mark.julia
    def test_highs_takes_every_value(self):
        # `simplex_scale_strategy` offered 5 and 6, which HiGHS rejects
        from esfex.bridge.adapters import _solver_options_to_julia
        from esfex.bridge.julia_setup import get_julia
        from esfex.config.solver import SOLVER_OPTIONS
        build = get_julia().seval(
            'o -> (ESFEX.JuMP.Model(ESFEX.create_optimizer(solver_name = "highs",'
            ' solver_options = o)); true)')
        for opt in SOLVER_OPTIONS["highs"]:
            for v in opt.get("values") or opt.get("choices") or [opt["default"]]:
                assert build(_solver_options_to_julia({opt["attr"]: v}, "highs"))

    @pytest.mark.julia
    def test_a_retired_option_is_dropped_and_an_unknown_name_is_refused(self, caplog):
        from esfex.bridge.adapters import _solver_options_to_julia, reset_run_warnings
        reset_run_warnings()
        # Written by the Studio until 0.4.5; HiGHS renamed it
        d = _solver_options_to_julia({"solver": "pdlp", "pdlp_scaling": True}, "highs")
        assert {str(k) for k in d.keys()} == {"solver"}
        assert "no longer has it" in caplog.text
        d = _solver_options_to_julia({"simplex_scale_strategy": "max_value"}, "highs")
        assert d["simplex_scale_strategy"] == 4
        with pytest.raises(ValueError, match="max_equilibration.*equilibration, forced"):
            _solver_options_to_julia({"simplex_scale_strategy": "max_equilibration"}, "highs")

    def test_labels_name_highs_values(self):
        # 2, 3 and 4 of the scaling were named as something else, and PAMI
        # and SIP were the other way round
        from esfex.config.solver import SOLVER_OPTIONS
        table = {o["key"]: dict(zip(o["choices"], o["values"]))
                 for o in SOLVER_OPTIONS["highs"] if o.get("values")}
        assert table["simplex_strategy"] == {
            "choose": 0, "dual_serial": 1, "dual_sip": 2, "dual_pami": 3, "primal": 4}
        assert table["simplex_scale_strategy"] == {
            "off": 0, "choose": 1, "equilibration": 2, "forced_equilibration": 3,
            "max_value": 4}
        assert table["pdlp_scaling_mode"]["ruiz_pc"] == 5


class TestBarrierOptionsUnderAutoMethod:
    def test_crossover_off_with_auto_method(self):
        from esfex.bridge.adapters import _barrier_options_under_auto_method as f
        assert f({"Method": -1, "Crossover": 0}, "gurobi")
        assert f({"method": "auto", "crossover": "off"}, "gurobi")
        assert f({"Crossover": 0}, "gurobi")  # Method left at its default

    def test_no_hint_otherwise(self):
        from esfex.bridge.adapters import _barrier_options_under_auto_method as f
        assert not f({"Method": 2, "Crossover": 0}, "gurobi")     # barrier selected
        assert not f({"Method": -1, "Crossover": -1}, "gurobi")   # crossover on
        assert not f({"Method": -1}, "gurobi")
        assert not f({"Method": -1, "Crossover": 0}, "highs")

    @pytest.mark.julia
    def test_logged_once_and_options_forwarded(self, caplog):
        import logging
        from esfex.bridge.adapters import _solver_options_to_julia, reset_run_warnings
        reset_run_warnings()
        opts = {"Method": -1, "Crossover": 0, "BarConvTol": 1e-9}
        with caplog.at_level(logging.WARNING, logger="esfex.bridge.adapters"):
            d1 = _solver_options_to_julia(opts, "gurobi")
            _solver_options_to_julia(opts, "gurobi")
        assert {str(k) for k in d1.keys()} == {"Method", "Crossover", "BarConvTol"}
        hints = [r for r in caplog.records if "concurrent optimizer" in r.getMessage()]
        assert len(hints) == 1
        assert not any("Dropping solver option" in r.getMessage() for r in caplog.records)
