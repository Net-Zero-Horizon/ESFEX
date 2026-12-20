"""Coverage tests for esfex.models.hazard_assessment.

These tests focus on the pure / deterministic, network-free parts of the
module: utility functions, fragility curves, the fragility library, composite
risk assessment, scenario generation, resilience metrics, ISO report
generation, risk-criteria evaluation, and the offline fetcher paths
(ScreeningFetcher with empty input, factory + registry).

Networked fetchers are NOT exercised against live endpoints.
"""
from __future__ import annotations

import numpy as np
import pytest

from esfex.models import hazard_assessment as ha
from esfex.models.hazard_assessment import (
    CompositeRiskAssessment,
    CycloneFetcher,
    FloodFetcher,
    FragilityCurve,
    FragilityLibrary,
    HazardIntensityMap,
    ISOReportGenerator,
    NodeRiskProfile,
    ResilienceAnalyzer,
    ScenarioGenerator,
    ScreeningFetcher,
    SeaLevelFetcher,
    SeismicFetcher,
    create_fetcher,
    evaluate_risk_criteria,
    get_available_sources,
)


# ---------------------------------------------------------------------------
# FragilityCurve
# ---------------------------------------------------------------------------

def test_fragility_curve_zero_im_returns_zero():
    c = FragilityCurve("solar_pv", "flood", "complete", 1.0, 0.4)
    assert c.evaluate(0.0) == 0.0
    assert c.evaluate(-5.0) == 0.0


def test_fragility_curve_at_median_is_half():
    c = FragilityCurve("solar_pv", "flood", "complete", 1.0, 0.4)
    assert c.evaluate(1.0) == pytest.approx(0.5, abs=1e-9)


def test_fragility_curve_monotonic_increasing():
    c = FragilityCurve("solar_pv", "earthquake", "complete", 0.5, 0.5)
    lo = c.evaluate(0.1)
    mid = c.evaluate(0.5)
    hi = c.evaluate(2.0)
    assert 0.0 < lo < mid < hi < 1.0
    assert mid == pytest.approx(0.5, abs=1e-9)


def test_fragility_curve_bounds():
    c = FragilityCurve("battery", "cyclone", "complete", 30.0, 0.3)
    assert 0.0 <= c.evaluate(1.0) <= 1.0
    assert c.evaluate(1e6) == pytest.approx(1.0, abs=1e-6)


# ---------------------------------------------------------------------------
# FragilityLibrary
# ---------------------------------------------------------------------------

def test_library_loads_builtins():
    lib = FragilityLibrary()
    assert len(lib.get_all_curves()) == len(ha._BUILTIN_CURVES)


def test_library_component_and_hazard_types():
    lib = FragilityLibrary()
    assert "solar_pv" in lib.component_types
    assert "battery" in lib.component_types
    assert "earthquake" in lib.hazard_types
    assert "sea_level_rise" in lib.hazard_types
    # wildfire has no curve: a share lost when the site burns
    assert "wildfire" not in lib.hazard_types


def test_wildfire_damage_is_the_burn_probability_times_the_share_lost():
    lib = FragilityLibrary()
    p = lib.get_complete_damage_probability
    assert p("solar_pv", "wildfire", 0.05) == pytest.approx(0.05 * 0.30)
    assert p("diesel_gen", "wildfire", 0.05) == pytest.approx(0.05 * 0.30)
    assert p("transmission_line", "wildfire", 0.05) == pytest.approx(0.05 * 0.60)
    assert p("solar_pv", "wildfire", 0.0) == 0.0
    # a cell of savanna burns more than once a year: still a probability
    assert p("transmission_line", "wildfire", 5.0) == 1.0
    assert p("unknown_component", "wildfire", 0.05) == 0.0
    assert lib.evaluate_damage_probability("solar_pv", "wildfire", 0.05) == {
        "complete": pytest.approx(0.015)}


def test_wildfire_curves_loaded_by_the_user_take_the_place_of_the_share():
    lib = FragilityLibrary()

    class _Curve:
        damage_state, im_median, beta = "complete", 0.1, 0.5

    class _Cfg:
        component_type, hazard_type, source = "solar_pv", "wildfire", "custom"
        curves = [_Curve()]

    lib.load_from_config([_Cfg()])
    assert lib.get_complete_damage_probability(
        "solar_pv", "wildfire", 0.1) == pytest.approx(0.5)


def test_library_get_curves_known_pair():
    lib = FragilityLibrary()
    curves = lib.get_curves("solar_pv", "earthquake")
    assert len(curves) >= 1
    assert all(isinstance(c, FragilityCurve) for c in curves)
    assert all(c.component_type == "solar_pv" for c in curves)


def test_library_get_curves_unknown_pair_empty():
    lib = FragilityLibrary()
    assert lib.get_curves("nonexistent", "earthquake") == []


def test_library_default_epistemic_beta_assigned():
    # NHESS-2024 curves with no explicit beta_e get 0.25
    lib = FragilityLibrary()
    nhess = [
        c for c in lib.get_curves("solar_pv", "earthquake")
        if c.source == "NHESS-2024"
    ]
    assert nhess
    assert all(c.beta_epistemic == 0.25 for c in nhess)


def test_library_explicit_epistemic_beta_preserved():
    lib = FragilityLibrary()
    # wind_turbine flood 'slight' has explicit beta_e=0.3 (its source's
    # default is 0.25)
    curves = lib.get_curves("wind_turbine", "flood")
    slight = [c for c in curves if c.damage_state == "slight"][0]
    assert slight.beta_epistemic == 0.3
    assert slight.source_quality == "analytical"


def test_evaluate_damage_probability_returns_all_states():
    lib = FragilityLibrary()
    probs = lib.evaluate_damage_probability("solar_pv", "earthquake", 0.6)
    assert set(probs.keys()) >= {"slight", "moderate", "extensive", "complete"}
    # slight median (0.3) < complete median (1.2) => slight prob higher
    assert probs["slight"] > probs["complete"]


def test_evaluate_damage_probability_unknown_empty():
    lib = FragilityLibrary()
    assert lib.evaluate_damage_probability("foo", "bar", 1.0) == {}


def test_get_complete_damage_probability_present():
    lib = FragilityLibrary()
    p = lib.get_complete_damage_probability("solar_pv", "flood", 1.5)
    # median for complete flood is 1.5 => ~0.5
    assert p == pytest.approx(0.5, abs=1e-6)


def test_get_complete_damage_probability_absent_returns_zero():
    lib = FragilityLibrary()
    # transmission_line / sea_level_rise has only 'complete' actually;
    # use a pair lacking a complete curve: none obvious, so use unknown pair.
    assert lib.get_complete_damage_probability("foo", "bar", 5.0) == 0.0


def test_load_from_config_overrides_builtin():
    lib = FragilityLibrary()

    class _Curve:
        def __init__(self, ds, med, beta):
            self.damage_state = ds
            self.im_median = med
            self.beta = beta

    class _Cfg:
        component_type = "solar_pv"
        hazard_type = "earthquake"
        source = "custom"
        curves = [_Curve("complete", 2.0, 0.5)]

    lib.load_from_config([_Cfg()])
    curves = lib.get_curves("solar_pv", "earthquake")
    assert len(curves) == 1
    assert curves[0].source == "custom"
    assert curves[0].im_median == 2.0
    # missing attributes default
    assert curves[0].beta_epistemic == 0.0
    assert curves[0].source_quality == "analytical"


# ---------------------------------------------------------------------------
# evaluate_risk_criteria
# ---------------------------------------------------------------------------

def _profile(idx, eal, cr):
    return NodeRiskProfile(
        node_index=idx,
        coordinates=(0.0, 0.0),
        hazard_intensities={},
        component_failure_probs={},
        composite_risk=cr,
        expected_annual_loss=eal,
        dominant_hazard="none",
    )


def test_evaluate_risk_criteria_classifications():
    profiles = [
        _profile(0, 500.0, 0.001),       # negligible / low
        _profile(1, 10_000.0, 0.02),     # tolerable_low / medium
        _profile(2, 100_000.0, 0.10),    # tolerable_high / high
        _profile(3, 1_000_000.0, 0.50),  # intolerable / very_high
    ]
    evals = evaluate_risk_criteria(profiles)
    assert [e.classification for e in evals] == [
        "negligible", "tolerable_low", "tolerable_high", "intolerable",
    ]
    assert [e.risk_band for e in evals] == ["low", "medium", "high", "very_high"]
    # Only intolerable / very_high requires action
    assert [e.action_required for e in evals] == [False, False, False, True]
    assert "ACTION REQUIRED" in evals[3].justification


def test_evaluate_risk_criteria_action_on_very_high_band_only():
    # Low EAL but very high composite risk still triggers action
    evals = evaluate_risk_criteria([_profile(0, 100.0, 0.9)])
    assert evals[0].classification == "negligible"
    assert evals[0].risk_band == "very_high"
    assert evals[0].action_required is True


def test_evaluate_risk_criteria_custom_thresholds():
    profiles = [_profile(0, 2_000.0, 0.02)]
    evals = evaluate_risk_criteria(profiles, criteria={
        "eal_negligible": 5_000.0,
        "composite_risk_low": 0.10,
    })
    # 2000 < 5000 => negligible; 0.02 < 0.10 => low
    assert evals[0].classification == "negligible"
    assert evals[0].risk_band == "low"


# ---------------------------------------------------------------------------
# Factory / registry
# ---------------------------------------------------------------------------

def test_create_fetcher_known_types():
    for ht, cls in [
        ("earthquake", SeismicFetcher),
        ("cyclone", CycloneFetcher),
        ("flood", FloodFetcher),
        ("sea_level_rise", SeaLevelFetcher),
        ("screening", ScreeningFetcher),
    ]:
        f = create_fetcher(ht)
        assert isinstance(f, cls)


def test_create_fetcher_unknown_raises():
    with pytest.raises(ValueError):
        create_fetcher("nonexistent_hazard")


def test_create_fetcher_source_selection():
    f = create_fetcher("earthquake", source="user_raster")
    assert f._active_source == "user_raster"
    # invalid source ignored, falls back to default
    f2 = create_fetcher("earthquake", source="bogus")
    assert f2._active_source == "gem"


def test_get_available_sources():
    assert set(get_available_sources("earthquake")) == {"gem", "user_raster"}
    assert set(get_available_sources("cyclone")) == {"storm"}
    assert set(get_available_sources("flood")) == {"aqueduct"}
    assert set(get_available_sources("sea_level_rise")) == {"aqueduct"}
    assert set(get_available_sources("tsunami")) == {"gtm"}
    assert set(get_available_sources("volcanic")) == {"user_raster"}
    assert get_available_sources("nonexistent") == {}


# ---------------------------------------------------------------------------
# ScreeningFetcher empty input (network-free)
# ---------------------------------------------------------------------------

def test_screening_fetch_empty_nodes():
    f = ScreeningFetcher()
    hmap = f.fetch([])
    assert hmap.hazard_type == "screening"
    assert hmap.node_intensities == {}
    assert hmap.metadata["n_nodes"] == 0


# ---------------------------------------------------------------------------
# CompositeRiskAssessment
# ---------------------------------------------------------------------------

def _hazard_map(hazard_type, node_intensities):
    return HazardIntensityMap(
        hazard_type=hazard_type,
        source="test",
        intensity_measure="x",
        units="u",
        return_periods=sorted({rp for d in node_intensities.values() for rp in d}),
        node_intensities=node_intensities,
    )


def test_combine_hazards_empty():
    cra = CompositeRiskAssessment()
    assert cra.combine_hazards({}) == 0.0


def test_combine_hazards_independent():
    cra = CompositeRiskAssessment(combination_method="independent")
    # 1 - (1-0.5)(1-0.5) = 0.75
    assert cra.combine_hazards({"a": 0.5, "b": 0.5}) == pytest.approx(0.75)


def test_combine_hazards_single_value():
    cra = CompositeRiskAssessment(combination_method="independent")
    assert cra.combine_hazards({"a": 0.3}) == pytest.approx(0.3)


def test_combine_hazards_mcda_mean():
    cra = CompositeRiskAssessment(combination_method="mcda")
    assert cra.combine_hazards({"a": 0.2, "b": 0.4}) == pytest.approx(0.3)


def test_combine_hazards_copula_single_returns_value():
    cra = CompositeRiskAssessment(combination_method="copula")
    assert cra.combine_hazards({"a": 0.4}) == pytest.approx(0.4)


def test_combine_hazards_copula_two_between_max_and_independent():
    cra = CompositeRiskAssessment(combination_method="copula")
    out = cra.combine_hazards({"a": 0.3, "b": 0.3})
    independent = 1 - (1 - 0.3) ** 2
    # Positive correlation => combined risk <= independent, >= max marginal
    assert 0.3 <= out <= independent + 1e-9


def test_compute_eal_no_intensity_returns_zero():
    cra = CompositeRiskAssessment()
    hmap = _hazard_map("earthquake", {})
    assert cra.compute_eal(0, hmap, "solar_pv", 1000.0) == 0.0


def test_compute_eal_positive():
    cra = CompositeRiskAssessment()
    # High PGA across two return periods => nonzero EAL
    hmap = _hazard_map("earthquake", {0: {100: 1.0, 475: 1.5}})
    eal = cra.compute_eal(0, hmap, "solar_pv", 1000.0)
    assert eal > 0.0


def test_compute_eal_single_rp():
    cra = CompositeRiskAssessment()
    hmap = _hazard_map("earthquake", {0: {475: 2.0}})
    eal = cra.compute_eal(0, hmap, "solar_pv", 1000.0)
    assert eal >= 0.0


def _in_state(lib, comp, hazard, im):
    """P(DS = ds) by hand from the exceedance curves, slight to complete."""
    exceed = lib.evaluate_damage_probability(comp, hazard, im)
    states = [s for s in ("slight", "moderate", "extensive", "complete") if s in exceed]
    return {s: exceed[s] - (exceed[states[i + 1]] if i + 1 < len(states) else 0.0)
            for i, s in enumerate(states)}


def test_compute_eal_follows_risk_16():
    """Each level's loss counts with 1/RP_k - 1/RP_{k+1}, the last with 1/RP_K,
    and the loss of a level is the damage ratio of each state (Hazus Table
    11-18, generation plants) weighted by the probability of being in it."""
    cra = CompositeRiskAssessment()
    ims = {100: 0.6, 475: 1.0, 500: 1.5}
    hmap = _hazard_map("earthquake", {0: ims})
    ratio = {"slight": 0.08, "moderate": 0.35, "extensive": 0.72, "complete": 1.00}
    loss = {rp: sum(p * ratio[s] for s, p in
                    _in_state(cra.fragility, "solar_pv", "earthquake", im).items())
            for rp, im in ims.items()}
    assert 0.0 < loss[100] < loss[475] < loss[500]
    expected = 1000.0 * (
        (1 / 100 - 1 / 475) * loss[100] + (1 / 475 - 1 / 500) * loss[475]
        + (1 / 500) * loss[500]
    )
    assert cra.compute_eal(0, hmap, "solar_pv", 1000.0) == pytest.approx(expected, rel=1e-12)


def test_damage_ratios_by_component_class():
    """Hazus 6.1 Table 11-18: substations, generation plants, electric default."""
    assert ha.damage_ratios("transformer") == ha.damage_ratios("substation") == {
        "slight": 0.05, "moderate": 0.11, "extensive": 0.55, "complete": 1.00}
    assert ha.damage_ratios("transmission_line") == {
        "slight": 0.05, "moderate": 0.15, "extensive": 0.60, "complete": 1.00}
    assert ha.damage_ratios("wind_turbine") == ha.damage_ratios("anything") == {
        "slight": 0.08, "moderate": 0.35, "extensive": 0.72, "complete": 1.00}
    cra = CompositeRiskAssessment()
    hmap = _hazard_map("cyclone", {0: {100: 45.0}})
    p = _in_state(cra.fragility, "substation", "cyclone", 45.0)
    assert cra.compute_eal(0, hmap, "substation", 1000.0) == pytest.approx(
        1000.0 / 100 * (0.05 * p["slight"] + 0.11 * p["moderate"] + p["complete"]))


def test_damage_state_probabilities_skip_the_states_a_curve_set_lacks():
    """Transmission line under cyclone has slight, moderate and complete:
    moderate takes the difference to complete, complete keeps its own."""
    lib = FragilityLibrary()
    exceed = lib.evaluate_damage_probability("transmission_line", "cyclone", 40.0)
    probs = lib.damage_state_probabilities("transmission_line", "cyclone", 40.0)
    assert list(probs) == ["slight", "moderate", "complete"]
    assert probs["slight"] == pytest.approx(exceed["slight"] - exceed["moderate"])
    assert probs["moderate"] == pytest.approx(exceed["moderate"] - exceed["complete"])
    assert probs["complete"] == pytest.approx(exceed["complete"])
    assert sum(probs.values()) == pytest.approx(exceed["slight"])


def test_damage_state_probabilities_of_crossing_curves_are_not_negative():
    lib = FragilityLibrary()

    class _C:
        def __init__(self, ds, median, beta):
            self.damage_state, self.im_median, self.beta = ds, median, beta

    class _Cfg:
        component_type, hazard_type, source = "x", "flood", "custom"
        # complete listed first and steeper: it crosses slight at low depth
        curves = [_C("complete", 1.0, 0.1), _C("slight", 0.5, 2.0)]

    lib.load_from_config([_Cfg()])
    assert list(lib.evaluate_damage_probability("x", "flood", 0.9)) == [
        "slight", "complete"]
    probs = lib.damage_state_probabilities("x", "flood", 1.5)
    assert lib.evaluate_damage_probability("x", "flood", 1.5)["complete"] > (
        lib.evaluate_damage_probability("x", "flood", 1.5)["slight"])
    assert probs["slight"] == 0.0
    assert probs["complete"] == pytest.approx(
        lib.evaluate_damage_probability("x", "flood", 1.5)["complete"])


def test_expected_downtime_is_hazus_eq_8_3():
    """Substation under a 45 m/s cyclone: slight 1 d, moderate 3 d, complete
    30 d (Hazus Table 8-27), each weighted by the probability of the state."""
    cra = CompositeRiskAssessment()
    probs = _in_state(cra.fragility, "substation", "cyclone", 45.0)
    expected = 24.0 * (probs["slight"] * 1.0 + probs["moderate"] * 3.0
                       + probs["complete"] * 30.0)
    assert cra.expected_downtime_hours("substation", "cyclone", 45.0) == (
        pytest.approx(expected, rel=1e-12))
    assert cra.expected_downtime_hours("substation", "cyclone", 45.0) == (
        pytest.approx(214.57, abs=0.01))
    assert cra.expected_downtime_hours("substation", "cyclone", 0.0) == 0.0
    assert cra.expected_downtime_hours("foo", "bar", 45.0) == 0.0


def test_restoration_days_by_component_class():
    cra = CompositeRiskAssessment()
    # a transmission line is 3 days in any state (Ouyang & Dueñas-Osorio)
    p = cra.fragility.evaluate_damage_probability("transmission_line", "cyclone", 40.0)
    assert cra.expected_downtime_hours("transmission_line", "cyclone", 40.0) == (
        pytest.approx(72.0 * p["slight"]))
    # a transformer takes the substation row, a battery the generation row
    p = cra.fragility.evaluate_damage_probability("transformer", "flood", 0.5)
    assert list(p) == ["complete"]
    assert cra.expected_downtime_hours("transformer", "flood", 0.5) == (
        pytest.approx(24 * 30.0 * p["complete"]))
    p = _in_state(cra.fragility, "battery", "flood", 0.2)
    assert cra.expected_downtime_hours("battery", "flood", 0.2) == pytest.approx(
        24 * (0.5 * p["slight"] + 3.6 * p["moderate"] + 65.0 * p["complete"]))


def test_restoration_days_of_the_config_replace_the_built_in_ones():
    from esfex.config.schema import RiskConfig

    cfg = RiskConfig(restoration_days={"substation": {"complete": 60.0},
                                       "my_plant": {"complete": 10.0}})
    cra = CompositeRiskAssessment(restoration_days=cfg.restoration_days)
    assert cra.restoration_days["substation"] == {
        "slight": 1.0, "moderate": 3.0, "extensive": 7.0, "complete": 60.0}
    # a type the table does not list takes the generation row for the rest
    assert cra._restoration_days_of("my_plant") == {
        "slight": 0.5, "moderate": 3.6, "extensive": 22.0, "complete": 10.0}
    assert cra._restoration_days_of("unknown") == {
        "slight": 0.5, "moderate": 3.6, "extensive": 22.0, "complete": 65.0}
    assert RiskConfig().restoration_days["transmission_line"] == {
        s: 3.0 for s in ("slight", "moderate", "extensive", "complete")}
    with pytest.raises(ValueError, match="unknown damage state"):
        RiskConfig(restoration_days={"substation": {"total": 1.0}})
    with pytest.raises(ValueError, match=">= 0"):
        RiskConfig(restoration_days={"substation": {"complete": -1.0}})


def test_coastal_flooding_takes_the_flood_curves():
    lib = FragilityLibrary()
    for comp in lib.component_types:
        flood = [(c.damage_state, c.im_median, c.beta)
                 for c in lib.get_curves(comp, "flood")]
        coastal = [(c.damage_state, c.im_median, c.beta)
                   for c in lib.get_curves(comp, "sea_level_rise")]
        assert coastal == flood, comp


def test_compute_eal_ignores_an_intensity_without_return_period():
    cra = CompositeRiskAssessment()
    hmap = _hazard_map("flood", {0: {0: 5.0}})
    assert cra.fragility.get_complete_damage_probability("solar_pv", "flood", 5.0) > 0.0
    assert cra.compute_eal(0, hmap, "solar_pv", 1000.0) == 0.0


def test_annual_unavailability_is_a_rate_not_the_extreme_event():
    """The 500-year intensity destroys the component almost surely, yet it is
    out of service well under 1 % of the time."""
    cra = CompositeRiskAssessment()
    ims = {100: 0.6, 475: 1.0, 500: 1.5}
    p = {rp: cra.fragility.get_complete_damage_probability("solar_pv", "earthquake", im)
         for rp, im in ims.items()}
    hours = {rp: cra.expected_downtime_hours("solar_pv", "earthquake", im)
             for rp, im in ims.items()}
    expected = (
        (1 / 100 - 1 / 475) * hours[100] + (1 / 475 - 1 / 500) * hours[475]
        + (1 / 500) * hours[500]
    ) / 8760
    u = cra.annual_unavailability("solar_pv", "earthquake", ims)
    assert u == pytest.approx(expected, rel=1e-12)
    # no event keeps it out longer than the 65 days of complete damage
    assert u <= (1 / 100) * 65 / 365
    assert u < p[500]


def test_compute_eal_of_an_annual_probability_hazard():
    """A wildfire's burn probability has no return period and is an event."""
    cra = CompositeRiskAssessment()
    hmap = _hazard_map("wildfire", {0: {0: 0.1}})
    assert cra.compute_eal(0, hmap, "solar_pv", 1000.0) == pytest.approx(0.1 * 0.30 * 1000.0)


def test_annual_unavailability_of_a_burn_probability():
    """Burning once in 20 years and losing 30 % of the plant, out for the 65
    days of complete damage of a generation plant when it happens."""
    cra = CompositeRiskAssessment()
    assert cra.annual_unavailability(
        "solar_pv", "wildfire", {0: 0.05}) == pytest.approx(0.05 * 0.30 * 65 / 365)
    # the complete-state restoration of the configuration counts
    short = CompositeRiskAssessment(
        restoration_days={"solar_pv": {"complete": 6.5}})
    assert short.annual_unavailability(
        "solar_pv", "wildfire", {0: 0.05}) == pytest.approx(0.05 * 0.30 * 6.5 / 365)


def test_an_intensity_without_return_period_is_no_event():
    """Only a hazard given as an annual probability has an event at key 0."""
    cra = CompositeRiskAssessment()
    assert cra.fragility.get_complete_damage_probability("solar_pv", "flood", 5.0) > 0.0
    assert cra.annual_unavailability("solar_pv", "flood", {0: 5.0}) == 0.0
    assert cra.annual_unavailability("solar_pv", "sea_level_rise", {0: 5.0}) == 0.0
    assert cra.annual_unavailability("solar_pv", "flood", {}) == 0.0


def test_annual_unavailability_is_capped_at_one():
    cra = CompositeRiskAssessment(
        restoration_days={"substation": {"complete": 1e6}})
    assert cra.annual_unavailability("substation", "flood", {2: 5.0}) == 1.0


def test_assess_basic_pipeline():
    cra = CompositeRiskAssessment()
    quake = _hazard_map("earthquake", {0: {475: 1.5}, 1: {475: 0.01}})
    node_components = {0: ["solar_pv"], 1: ["solar_pv"]}
    profiles = cra.assess([quake], node_components)
    assert len(profiles) == 2
    p0 = [p for p in profiles if p.node_index == 0][0]
    p1 = [p for p in profiles if p.node_index == 1][0]
    # High PGA node has higher composite risk
    assert p0.composite_risk > p1.composite_risk
    assert p0.dominant_hazard == "earthquake"
    assert p0.expected_annual_loss > 0


def test_assess_with_coordinates_and_values():
    cra = CompositeRiskAssessment()
    quake = _hazard_map("earthquake", {0: {475: 1.5}})
    profiles = cra.assess(
        [quake],
        {0: ["solar_pv"]},
        component_values={0: {"solar_pv": 1_000_000.0}},
        node_coordinates={0: (12.3, -45.6)},
    )
    assert profiles[0].coordinates == (12.3, -45.6)
    assert profiles[0].expected_annual_loss > 0


def test_assess_no_hazard_for_node():
    cra = CompositeRiskAssessment()
    quake = _hazard_map("earthquake", {0: {475: 1.0}})
    profiles = cra.assess([quake], {5: ["solar_pv"]})
    assert profiles[0].composite_risk == 0.0
    assert profiles[0].dominant_hazard == "none"


def test_assess_cvar_measure_runs():
    cra = CompositeRiskAssessment(risk_measure="cvar")
    quake = _hazard_map("earthquake", {0: {100: 1.0, 475: 1.5}})
    profiles = cra.assess(
        [quake], {0: ["solar_pv"]},
        component_values={0: {"solar_pv": 100_000.0}},
    )
    assert profiles[0].expected_annual_loss >= 0.0


def test_assess_minimax_measure_runs():
    cra = CompositeRiskAssessment(risk_measure="minimax_regret")
    quake = _hazard_map("earthquake", {0: {100: 1.0, 475: 1.5}})
    profiles = cra.assess(
        [quake], {0: ["solar_pv"]},
        component_values={0: {"solar_pv": 100_000.0}},
    )
    assert profiles[0].expected_annual_loss >= 0.0


def test_compute_risk_coefficients():
    cra = CompositeRiskAssessment()
    quake = _hazard_map("earthquake", {0: {475: 1.5}})
    profiles = cra.assess([quake], {0: ["solar_pv", "battery"]})
    gen_map = {"g0": (0, "solar_pv"), "g_missing": (99, "solar_pv")}
    bat_map = {"b0": (0, "battery")}
    gen_co, bat_co = cra.compute_risk_coefficients(profiles, gen_map, bat_map)
    # A 475-year event takes the unit out its expected downtime, 1/475 a year
    p_fail = profiles[0].component_failure_probs["solar_pv"]["earthquake"]
    assert p_fail > 0.0
    hours = cra.expected_downtime_hours("solar_pv", "earthquake", 1.5)
    assert gen_co["g0"] == pytest.approx(1.0 - hours / 475 / 8760, abs=1e-4)
    assert gen_co["g0"] < 1.0
    # Missing node => 1.0 (no derating)
    assert gen_co["g_missing"] == 1.0
    assert 0.0 <= bat_co["b0"] <= 1.0


def test_compute_technology_risk_coefficients():
    cra = CompositeRiskAssessment()
    quake = _hazard_map("earthquake", {0: {475: 1.5}})
    profiles = cra.assess([quake], {0: ["solar_pv"]})
    coeffs = cra.compute_technology_risk_coefficients(profiles, "solar_pv", n_nodes=3)
    assert len(coeffs) == 3
    assert all(0.0 <= c <= 1.0 for c in coeffs)
    # nodes 1,2 absent => 1.0
    assert coeffs[1] == 1.0 and coeffs[2] == 1.0


def test_technology_risk_coefficient_where_no_element_of_its_type_is():
    """A candidate technology is derated where it would be built, though no
    element of its type sits there (only a substation was assessed)."""
    cra = CompositeRiskAssessment()
    quake = _hazard_map("earthquake", {0: {475: 1.5}})
    profiles = cra.assess([quake], {0: ["substation"]})
    assert "wind_turbine" not in profiles[0].component_annual_unavailability

    (coeff,) = cra.compute_technology_risk_coefficients(profiles, "wind_turbine", 1)
    hours = cra.expected_downtime_hours("wind_turbine", "earthquake", 1.5)
    assert coeff == pytest.approx(1.0 - hours / 475 / 8760, abs=1e-4)
    assert coeff < 1.0
    assert cra.risk_coefficient_at({"earthquake": {475: 1.5}}, "wind_turbine") == coeff
    assert cra.risk_coefficient_at({}, "wind_turbine") == 1.0


def test_monte_carlo_eal_runs():
    cra = CompositeRiskAssessment()
    quake = _hazard_map("earthquake", {0: {100: 1.0, 475: 1.5}})
    result = cra.monte_carlo_eal(
        [quake], {0: ["solar_pv"]},
        component_values={0: {"solar_pv": 100_000.0}},
        n_samples=30,
    )
    assert result.n_samples == 30
    assert result.eal_samples.shape == (30,)
    assert result.eal_mean >= 0.0
    assert result.eal_p5 <= result.eal_p50 <= result.eal_p95
    assert result.dominant_uncertainty in {"aleatory", "epistemic"}
    assert 0 in result.node_eal_samples


def test_monte_carlo_eal_restores_fragility_curves():
    cra = CompositeRiskAssessment()
    before = [
        (c.im_median, c.beta)
        for c in cra.fragility.get_curves("solar_pv", "earthquake")
    ]
    quake = _hazard_map("earthquake", {0: {475: 1.5}})
    cra.monte_carlo_eal([quake], {0: ["solar_pv"]}, n_samples=10)
    after = [
        (c.im_median, c.beta)
        for c in cra.fragility.get_curves("solar_pv", "earthquake")
    ]
    assert before == after


def test_sensitivity_sweep_structure_and_restore():
    cra = CompositeRiskAssessment()
    saved = (cra.cvar_alpha, cra.cvar_lambda, cra.risk_measure, cra.combination_method)
    quake = _hazard_map("earthquake", {0: {100: 1.0, 475: 1.5}})
    out = cra.sensitivity_sweep(
        [quake], {0: ["solar_pv"]},
        component_values={0: {"solar_pv": 100_000.0}},
    )
    assert set(out.keys()) == {"param_names", "low_values", "high_values", "base_value"}
    assert len(out["param_names"]) == len(out["low_values"]) == len(out["high_values"]) == 5
    # settings restored
    assert (cra.cvar_alpha, cra.cvar_lambda, cra.risk_measure, cra.combination_method) == saved


# ---------------------------------------------------------------------------
# ScenarioGenerator
# ---------------------------------------------------------------------------

def test_hazard_scenarios_one_per_hazard_and_return_period():
    """RISK-17c: every hazard and return period is one scenario that strikes
    all the locations, with the annual probability of that return period."""
    cra = CompositeRiskAssessment()
    quake = _hazard_map("earthquake", {0: {100: 0.4, 500: 1.8}, 1: {100: 0.2, 500: 0.9}})
    profiles = cra.assess([quake], {0: ["solar_pv", "battery"], 1: ["solar_pv"]})
    gmap = {"g0": (0, "solar_pv"), "g1": (1, "solar_pv")}
    bmap = {"b0": (0, "battery")}

    scenarios = ScenarioGenerator().generate_hazard_scenarios(profiles, gmap, bmap)

    assert [s["name"] for s in scenarios] == [
        "baseline_no_disaster", "earthquake_rp100", "earthquake_rp500"]
    baseline, rp100, rp500 = scenarios
    assert rp100["probability"] == pytest.approx(1 / 100 - 1 / 500)
    assert rp500["probability"] == pytest.approx(1 / 500)
    assert baseline["probability"] == pytest.approx(1 - 1 / 100)
    assert baseline["damage_fraction"] == {} and baseline["recovery_hours"] == 0

    lib = cra.fragility

    def out(component, im):
        """Probability of any damage state: the element is out of service."""
        return round(sum(lib.damage_state_probabilities(
            component, "earthquake", im).values()), 4)

    assert rp500["affected_nodes"] == [0, 1]
    assert rp500["damage_fraction"] == {
        "g0": out("solar_pv", 1.8), "g1": out("solar_pv", 0.9),
        "b0": out("battery", 1.8),
    }
    assert rp500["intensity_measure"] == 1.8
    # Recovery: the elements' expected downtimes over their damage, each
    # weighing 1 without capacities (RISK-17c)
    downtime = sum(cra.expected_downtime_hours(c, "earthquake", im)
                   for c, im in (("solar_pv", 1.8), ("solar_pv", 0.9), ("battery", 1.8)))
    assert rp500["recovery_hours"] == pytest.approx(
        downtime / sum(rp500["damage_fraction"].values()), rel=1e-3)
    assert 0 < rp500["recovery_hours"] < 8760


def test_hazard_scenarios_recovery_weighs_the_capacity_lost():
    """The scenario's capacity lost times its recovery is the elements'
    expected MWh out of service, Σ_g C_g E[T_g | im]."""
    cra = CompositeRiskAssessment()
    quake = _hazard_map("earthquake", {0: {500: 1.8}, 1: {500: 0.9}})
    profiles = cra.assess([quake], {0: ["solar_pv"], 1: ["battery"]})
    caps = {"g0": 300.0, "b1": 20.0}

    rp500 = ScenarioGenerator().generate_hazard_scenarios(
        profiles, {"g0": (0, "solar_pv")}, {"b1": (1, "battery")}, caps)[1]

    lost_mw = sum(caps[k] * f for k, f in rp500["damage_fraction"].items())
    lost_mwh = (300.0 * cra.expected_downtime_hours("solar_pv", "earthquake", 1.8)
                + 20.0 * cra.expected_downtime_hours("battery", "earthquake", 0.9))
    assert lost_mw * rp500["recovery_hours"] == pytest.approx(lost_mwh, rel=1e-3)


def test_hazard_scenarios_follow_the_restoration_table():
    """The user's restoration days set the recovery of the scenarios."""
    quake = _hazard_map("earthquake", {0: {500: 1.8}})
    profiles = CompositeRiskAssessment().assess([quake], {0: ["solar_pv"]})
    default = ScenarioGenerator().generate_hazard_scenarios(
        profiles, {"g0": (0, "solar_pv")})[1]
    doubled = ScenarioGenerator(restoration_days={"solar_pv": {
        s: 2 * d for s, d in ha.GENERATION_RESTORATION_DAYS.items()}},
    ).generate_hazard_scenarios(profiles, {"g0": (0, "solar_pv")})[1]
    assert doubled["recovery_hours"] == pytest.approx(
        2 * default["recovery_hours"], rel=1e-3)


def test_hazard_scenarios_add_up_to_the_annual_unavailability():
    """Probability × damage × recovery / 8760 over a hazard's scenarios is
    the element's annual unavailability (RISK-17b), the figure behind its
    coefficient."""
    cra = CompositeRiskAssessment()
    intensities = {100: 45.0, 475: 60.0, 500: 62.0}
    profiles = cra.assess([_hazard_map("cyclone", {0: intensities})], {0: ["solar_pv"]})

    scenarios = ScenarioGenerator().generate_hazard_scenarios(
        profiles, {"g0": (0, "solar_pv")})

    expected = sum(s["probability"] * s["damage_fraction"].get("g0", 0.0)
                   * s["recovery_hours"] / 8760 for s in scenarios)
    assert expected > 0
    assert expected == pytest.approx(
        cra.annual_unavailability("solar_pv", "cyclone", intensities), rel=1e-3)
    # The events are independent: the baseline is the year without any
    events = [s for s in scenarios if s["name"] != ha.BASELINE_SCENARIO]
    assert scenarios[0]["probability"] == pytest.approx(
        1 - sum(s["probability"] for s in events))


def test_baseline_probability_of_independent_hazards():
    """RISK-24: P_0 = Π_h (1 − Σ_k π_h,k); the hazards' events are not
    exclusive, so the baseline is not 1 minus all of them."""
    cra = CompositeRiskAssessment()
    quake = _hazard_map("earthquake", {0: {100: 1.0, 500: 1.8}})
    wind = _hazard_map("cyclone", {0: {50: 50.0, 500: 70.0}})
    profiles = cra.assess([quake, wind], {0: ["solar_pv"]})
    scenarios = ScenarioGenerator().generate_hazard_scenarios(
        profiles, {"g0": (0, "solar_pv")})
    assert scenarios[0]["probability"] == pytest.approx(
        (1 - 1 / 100) * (1 - 1 / 50), abs=1e-6)
    assert ha.no_event_probability(scenarios) == pytest.approx(
        scenarios[0]["probability"], abs=1e-6)


def test_hazard_scenarios_leave_out_the_burn_probability():
    """A wildfire's burn probability is each site's own: it reaches the
    unavailability, and it is no event that strikes every site at once."""
    cra = CompositeRiskAssessment()
    fire = _hazard_map("wildfire", {0: {0: 0.05}})
    profiles = cra.assess([fire], {0: ["solar_pv"]})
    assert profiles[0].component_annual_unavailability["solar_pv"]["wildfire"] == (
        pytest.approx(0.05 * 0.30 * 65 / 365))

    scenarios = ScenarioGenerator().generate_hazard_scenarios(
        profiles, {"g0": (0, "solar_pv")})

    assert [s["name"] for s in scenarios] == ["baseline_no_disaster"]


def test_hazard_scenarios_without_damage_are_only_the_baseline():
    cra = CompositeRiskAssessment()
    calm = _hazard_map("cyclone", {0: {100: 0.0, 500: 0.0}})
    profiles = cra.assess([calm], {0: ["solar_pv"]})
    scenarios = ScenarioGenerator().generate_hazard_scenarios(
        profiles, {"g0": (0, "solar_pv"), "elsewhere": (7, "solar_pv")})
    assert [s["name"] for s in scenarios] == ["baseline_no_disaster"]


def test_generate_climate_scenarios_defaults():
    gen = ScenarioGenerator()
    scens = gen.generate_climate_scenarios()
    assert [s["ssp_pathway"] for s in scens] == ["SSP2-4.5", "SSP5-8.5"]
    assert all(s["delta_source"] == "ipcc-ar6-global" for s in scens)
    assert all("temperature_delta" in s for s in scens)
    assert sum(s["probability"] for s in scens) == pytest.approx(1.0, abs=1e-3)


def test_generate_climate_scenarios_site_deltas():
    gen = ScenarioGenerator()
    site_deltas = {
        "SSP2-4.5": {
            "temperature_delta": {2030: 0.8},
            "ghi_delta_fraction": {2030: 0.01},
            "wind_speed_delta_fraction": {2030: -0.02},
        }
    }
    scens = gen.generate_climate_scenarios(
        ssp_pathways=["SSP2-4.5"], site_deltas=site_deltas,
    )
    assert scens[0]["delta_source"] == "nex-gddp"
    assert scens[0]["temperature_delta"] == {2030: 0.8}


def test_generate_climate_scenarios_unknown_ssp_falls_back():
    gen = ScenarioGenerator()
    scens = gen.generate_climate_scenarios(ssp_pathways=["SSP9-9.9"])
    # falls back to SSP2-4.5 deltas
    assert scens[0]["temperature_delta"][2050] == 1.2


def test_build_scenario_tree_under_limit():
    gen = ScenarioGenerator()
    climate = [{"name": "c1", "probability": 0.5}]
    hazard = [{"name": "h1", "probability": 0.5}]
    rc, rh = gen.build_scenario_tree(climate, hazard, max_scenarios=20)
    assert rc == climate and rh == hazard


def test_build_scenario_tree_reduction():
    gen = ScenarioGenerator()
    climate = [{"name": "c1", "probability": 1.0}]
    hazard = [
        {"name": "baseline_no_disaster", "probability": 0.5},
        {"name": "h1", "probability": 0.3},
        {"name": "h2", "probability": 0.15},
        {"name": "h3", "probability": 0.05},
    ]
    rc, rh = gen.build_scenario_tree(climate, hazard, max_scenarios=3)
    assert rc == climate
    # max_scenarios - len(climate) = 2 kept: the baseline and h1. An event
    # left out becomes a year without it; h1 keeps its probability.
    assert [s["name"] for s in rh] == ["baseline_no_disaster", "h1"]
    assert rh[1]["probability"] == 0.3
    assert rh[0]["probability"] == pytest.approx(1 - 0.3)


# ---------------------------------------------------------------------------
# ResilienceAnalyzer (RISK-22 to RISK-24)
# ---------------------------------------------------------------------------

def _load_50_90():
    """Half the year at 50 MW, half at 90 MW."""
    return np.array([50.0] * 4380 + [90.0] * 4380)


def _event(name, prob, damage, hours, hazard="earthquake"):
    return {"name": name, "probability": prob, "hazard_type": hazard,
            "damage_fraction": damage, "recovery_hours": hours}


def test_resilience_metrics_by_state_enumeration():
    """C_s = 40 MW under a load of 50/90 MW for D = 876 h from a random
    start: every hour short, 30 MW short on average."""
    ra = ResilienceAnalyzer()
    scenarios = [
        {"name": ha.BASELINE_SCENARIO, "probability": 0.99,
         "damage_fraction": {}, "recovery_hours": 0},
        _event("quake", 0.01, {"g0": 0.6}, 876),
    ]
    m = ra.compute_metrics(scenarios, _load_50_90(), {"g0": 100.0})
    (sc,) = m.scenarios
    assert (sc.capacity_mw, sc.drop_mw, sc.drop_share, sc.duration_hours) == (
        40.0, 60.0, 0.6, 876.0)
    assert sc.lole_hours == pytest.approx(876.0)
    assert sc.eens_mwh == pytest.approx(876.0 * 30.0)
    # the intact 100 MW covers the 90 MW peak: only the event counts
    assert m.lole_hours == pytest.approx(0.01 * 876.0)
    assert m.eens_mwh == pytest.approx(0.01 * 876.0 * 30.0)
    assert m.lolp == pytest.approx(m.lole_hours / 8760)
    assert (m.intact_capacity_mw, m.peak_demand_mw) == (100.0, 90.0)
    assert m.annual_demand_mwh == pytest.approx(4380 * 140.0)
    assert m.no_event_probability == pytest.approx(0.99)


def test_resilience_metrics_partial_shortfall():
    """C_s = 70 MW: only the 90 MW hours are short, by 20 MW."""
    m = ResilienceAnalyzer().compute_metrics(
        [_event("quake", 0.02, {"g0": 0.3}, 876)], _load_50_90(), {"g0": 100.0})
    assert m.scenarios[0].lole_hours == pytest.approx(876.0 / 2)
    assert m.scenarios[0].eens_mwh == pytest.approx(876.0 * 10.0)
    assert m.eens_mwh == pytest.approx(0.02 * 876.0 * 10.0)


def test_resilience_metrics_intact_state_counts_the_rest_of_the_year():
    """An intact system below the peak is short in the hours it is intact."""
    m = ResilienceAnalyzer().compute_metrics(
        [_event("quake", 0.1, {"g0": 1.0}, 876)], _load_50_90(), {"g0": 80.0})
    intact_share = 1 - 0.1 * 876 / 8760
    assert m.lole_hours == pytest.approx(0.1 * 876 + intact_share * 4380)
    assert m.eens_mwh == pytest.approx(
        0.1 * 876 * 70 + intact_share * 8760 * 5)


def test_resilience_metrics_of_independent_hazards_add_up():
    load = _load_50_90()
    caps = {"g0": 60.0, "g1": 60.0}
    quake = _event("quake", 0.01, {"g0": 1.0}, 500)
    storm = _event("storm", 0.05, {"g1": 0.5}, 200, hazard="cyclone")
    ra = ResilienceAnalyzer()
    both = ra.compute_metrics([quake, storm], load, caps)
    one = ra.compute_metrics([quake], load, caps)
    other = ra.compute_metrics([storm], load, caps)
    assert both.eens_mwh == pytest.approx(one.eens_mwh + other.eens_mwh)
    assert both.no_event_probability == pytest.approx(0.99 * 0.95)


def test_resilience_metrics_edge_cases():
    ra = ResilienceAnalyzer()
    # no scenario, no load
    m = ra.compute_metrics(None, [], {"g0": 10.0})
    assert (m.lole_hours, m.eens_mwh, m.scenarios) == (0.0, 0.0, [])
    # damage of an element without capacity is no drop; a recovery past a
    # year lasts the year
    m = ra.compute_metrics(
        [_event("a", 0.01, {"other": 1.0}, 100), _event("b", 0.01, {"g0": 1.0}, 9e9)],
        _load_50_90(), {"g0": 100.0})
    a, b = m.scenarios
    assert (a.drop_mw, a.duration_hours, a.lole_hours) == (0.0, 0.0, 0.0)
    assert b.duration_hours == 8760.0 and b.lole_hours == pytest.approx(8760.0)


# ---------------------------------------------------------------------------
# ISOReportGenerator
# ---------------------------------------------------------------------------

def test_iso_report_minimal():
    gen = ISOReportGenerator()
    html = gen.generate_html({})
    assert html.startswith("<!DOCTYPE html>")
    assert "Executive Summary" in html
    assert "ISO 31000" in html
    assert "9. Appendices" in html


def test_iso_report_full_sections():
    gen = ISOReportGenerator()
    profiles = [_profile(0, 600_000.0, 0.5)]
    evals = evaluate_risk_criteria(profiles)
    metrics = ResilienceAnalyzer().compute_metrics(
        [_event("quake_rp500", 0.002, {"g0": 0.6}, 876)],
        _load_50_90(), {"g0": 100.0})
    flib = FragilityLibrary()
    state = {
        "risk_profiles": [{"expected_annual_loss": 600_000.0}],
        "node_coordinates": [(0.0, 0.0)],
        "hazard_maps": [_hazard_map("earthquake", {0: {475: 1.0}})],
        "combination_method": "independent",
        "risk_measure": "cvar",
        "cvar_alpha": 0.95,
        "fragility_library": flib,
    }
    html = gen.generate_html(
        state, risk_evaluations=evals, resilience_metrics=metrics,
        title="Test", date="2026-01-01", author="tester",
    )
    assert "Test" in html
    assert "tester" in html
    # intolerable node => action section present
    assert "Immediate Action" in html
    # appendix curve count
    assert f"{len(flib.get_all_curves())} curves loaded" in html
    # the system metrics and the scenario's drop and duration
    assert "LOLE" in html and "EENS" in html and "quake_rp500" in html
    for removed in ("Resilience Index", "SART", "Absorptive", "Redundancy", "RTO"):
        assert removed not in html


def test_iso_report_handles_dict_hazard_maps():
    gen = ISOReportGenerator()
    html = gen.generate_html({
        "hazard_maps": [{"hazard_type": "flood"}, {"hazard_type": "earthquake"}],
    })
    assert "earthquake" in html and "flood" in html


def test_iso_report_with_mc_result():
    gen = ISOReportGenerator()
    cra = CompositeRiskAssessment()
    quake = _hazard_map("earthquake", {0: {100: 1.0, 475: 1.5}})
    mc = cra.monte_carlo_eal([quake], {0: ["solar_pv"]}, n_samples=20)
    html = gen.generate_html({}, mc_result=mc)
    assert "Monte Carlo" in html
    assert "Dominant Uncertainty" in html
