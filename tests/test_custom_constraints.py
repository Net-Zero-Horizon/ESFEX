"""Tests for declarative user-defined optimization constraints (schema + adapter
name resolution). The Julia hook itself is covered by the Julia test suite."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from esfex.config.schema import (
    ConstraintTerm,
    CustomConstraintConfig,
    SystemConfig,
)


def _cc(**kw):
    base = dict(
        name="cap_gen", sense="<=", rhs=80.0,
        terms=[ConstraintTerm(variable="gen_output", index=["GasCC", "all"])],
    )
    base.update(kw)
    return CustomConstraintConfig(**base)


# ── Schema validation ──────────────────────────────────────────────────────

def test_linear_requires_terms():
    with pytest.raises(ValueError):
        CustomConstraintConfig(name="bad", type="linear", terms=[])


def test_defaults_and_fields():
    c = _cc()
    assert c.type == "linear" and c.target == "operational"
    assert c.terms[0].coefficient == 1.0
    assert c.sense == "<="


def test_invalid_sense_rejected():
    with pytest.raises(ValueError):
        _cc(sense="<")


def test_plugin_typed_needs_no_terms():
    c = CustomConstraintConfig(name="p", type="my_cap", terms=[],
                               params={"limit": 5})
    assert c.type == "my_cap" and c.params["limit"] == 5


# ── Adapter name → 1-based index resolution (pure, no Julia) ────────────────

def _sys(constraints):
    # Only the .keys() of generators/batteries matter for resolution.
    return SimpleNamespace(
        generators={"GasCC": object(), "Coal": object()},
        batteries={"Bat1": object()},
        custom_constraints=constraints,
    )


def test_resolve_generator_name_and_all():
    from esfex.bridge.adapters import resolve_custom_constraints
    specs = resolve_custom_constraints(_sys([_cc()]))
    assert len(specs) == 1
    term = specs[0]["terms"][0]
    assert term["index"] == [1, -1]          # GasCC → 1, "all" → -1
    assert specs[0]["sense"] == "<=" and specs[0]["rhs"] == 80.0


def test_resolve_second_generator_and_hour():
    from esfex.bridge.adapters import resolve_custom_constraints
    c = _cc(terms=[ConstraintTerm(variable="gen_output", index=["Coal", 3])])
    specs = resolve_custom_constraints(_sys([c]))
    assert specs[0]["terms"][0]["index"] == [2, 3]   # Coal → 2, hour 3 kept


def test_resolve_battery_name():
    from esfex.bridge.adapters import resolve_custom_constraints
    c = _cc(terms=[ConstraintTerm(variable="bat_soc", index=["Bat1", "all"])])
    specs = resolve_custom_constraints(_sys([c]))
    assert specs[0]["terms"][0]["index"] == [1, -1]


def test_unknown_generator_raises():
    from esfex.bridge.adapters import resolve_custom_constraints
    c = _cc(terms=[ConstraintTerm(variable="gen_output", index=["Ghost", "all"])])
    with pytest.raises(ValueError, match="unknown generator 'Ghost'"):
        resolve_custom_constraints(_sys([c]))


def test_no_constraints_returns_empty():
    from esfex.bridge.adapters import resolve_custom_constraints
    assert resolve_custom_constraints(_sys([])) == []


# ── Investment-target resolution (technology + year names → indices) ────────

def test_resolve_investment_tech_and_year():
    from esfex.bridge.adapters import resolve_investment_constraints
    cc = CustomConstraintConfig(
        name="cap_solar_invest", target="investment", sense="<=", rhs=500.0,
        terms=[ConstraintTerm(variable="tech_investment",
                              index=[2030, "SolarPV", "all"])],
    )
    tech_idx = {"SolarPV": 1, "Wind": 2}
    year_idx = {2025: 1, 2030: 2, 2035: 3}
    specs = resolve_investment_constraints([cc], tech_idx, {}, year_idx)
    assert len(specs) == 1
    # year 2030 → 2, SolarPV → 1, "all" → -1
    assert specs[0]["terms"][0]["index"] == [2, 1, -1]


def test_resolvers_filter_by_target():
    from esfex.bridge.adapters import (
        resolve_custom_constraints,
        resolve_investment_constraints,
    )
    inv = CustomConstraintConfig(
        name="i", target="investment", sense="<=", rhs=1.0,
        terms=[ConstraintTerm(variable="tech_investment",
                              index=[2030, "SolarPV", "all"])],
    )
    # operational resolver ignores investment-target constraints (no crash on
    # the unknown tech name, because the constraint is skipped entirely).
    assert resolve_custom_constraints(_sys([inv])) == []
    # …and the investment resolver ignores operational ones.
    assert resolve_investment_constraints([_cc()], {"SolarPV": 1}, {}, {2030: 1}) == []


# ── Integer and string-typed entries on named axes (#50) ────────────────────

def test_integer_on_unit_axis_is_a_position():
    from esfex.bridge.adapters import resolve_custom_constraints
    c = _cc(terms=[ConstraintTerm(variable="gen_output", index=[2, "all"])])
    specs = resolve_custom_constraints(_sys([c]))
    assert specs[0]["terms"][0]["index"] == [2, -1]   # 2nd generator (Coal)


def test_integer_matches_numeric_key_name_first():
    from esfex.bridge.adapters import resolve_custom_constraints
    c = _cc(terms=[ConstraintTerm(variable="gen_output", index=[1, "all"])])
    sys = SimpleNamespace(generators={"7": object(), "1": object()},
                          batteries={}, custom_constraints=[c])
    # The key "1" (2nd generator) wins over position 1
    assert resolve_custom_constraints(sys)[0]["terms"][0]["index"] == [2, -1]


def test_integer_out_of_range_on_unit_axis_raises():
    from esfex.bridge.adapters import resolve_custom_constraints
    c = _cc(terms=[ConstraintTerm(variable="gen_output", index=[3, "all"])])
    with pytest.raises(ValueError, match="unknown generator '3'"):
        resolve_custom_constraints(_sys([c]))


def test_year_given_as_string():
    from esfex.bridge.adapters import resolve_investment_constraints
    cc = CustomConstraintConfig(
        name="y", target="investment", sense="<=", rhs=1.0,
        terms=[ConstraintTerm(variable="tech_investment",
                              index=["2030", 1, "all"])],
    )
    specs = resolve_investment_constraints([cc], {"SolarPV": 1}, {}, {2025: 1, 2030: 2})
    assert specs[0]["terms"][0]["index"] == [2, 1, -1]


# ── Battery technologies, and the merge of systems ─────────────────────────


def _bat_cc(variable, tech, **kw):
    return CustomConstraintConfig(**{**dict(
        name="bat", target="investment", sense="<=", rhs=1.0,
        terms=[ConstraintTerm(variable=variable, index=["all", tech, "all"])]), **kw})


@pytest.mark.parametrize("variable", ["bat_tech_power_investment", "bat_tech_capacity_investment"])
def test_a_battery_variable_names_battery_technologies(variable):
    from esfex.bridge.adapters import resolve_investment_constraints

    def index(tech):
        (spec,) = resolve_investment_constraints(
            [_bat_cc(variable, tech)], {"SolarPV": 1}, {"lead": 1, "li_ion": 2}, {2030: 1})
        return spec["terms"][0]["index"]

    assert index("li_ion") == [-1, 2, -1] == index(2)
    with pytest.raises(ValueError, match="unknown battery technology 'SolarPV'"):
        index("SolarPV")


def _merged_entries(others, *variables_and_entries):
    """The names on the unit or technology axis of system B's terms, once a run
    has merged B with *others*. B has two nodes and one generator, ``gas``."""
    from esfex.config.schema import MetaNetworkConfig
    from esfex.runner import Orchestrator
    from tests.test_runner import _make_esfex_config, _make_generator, _make_system_config

    def system(name, unit, **update):
        gen = _make_generator("G", "Non-renewable", "Gas", [300.0, 0.0])
        return _make_system_config(num_nodes=2, generators={unit: gen}, name=name).model_copy(
            update=update)

    terms = [ConstraintTerm(variable=v, index=[e, "all"] if v == "gen_output" else ["all", e, "all"])
             for v, e in variables_and_entries]
    systems = {name: system(name, "coal") for name in others}
    systems["B"] = system("B", "gas", custom_constraints=[_cc(terms=terms)])
    _, merged, _ = Orchestrator._merge_systems(_make_esfex_config(
        systems["B"], systems=systems, meta_network=MetaNetworkConfig(systems=list(systems))))
    assert "B__gas" in merged.generators
    (constraint,) = merged.custom_constraints
    return [t.index[0 if t.variable == "gen_output" else 1] for t in constraint.terms]


@pytest.mark.parametrize("others", [(), ("A",)])
def test_a_position_stays_in_its_own_system(others):
    """A run merges its systems, one alone too: position 1 became the key
    ``B__1``, which nothing has."""
    assert _merged_entries(
        others, ("gen_output", 1), ("gen_output", "gas"), ("gen_output", 9),
        ("bat_tech_power_investment", "li_ion"),
    ) == ["B__gas", "B__gas", "B__9", "B__li_ion"]


def test_investment_terms_name_buses_of_their_own_system():
    """System A has two nodes and three buses: bus 1 of system B is the
    fourth of the run (a term on an investment moved by A's nodes: bus 3)."""
    from esfex.config.schema import BusConfig, MetaNetworkConfig
    from esfex.runner import Orchestrator
    from tests.test_runner import _make_esfex_config, _make_system_config

    buses = [BusConfig(bus_index=i, name=f"b{i}", parent_node=n, latitude=0.0, longitude=float(i))
             for i, n in enumerate((0, 0, 1))]
    terms = [ConstraintTerm(variable="tech_investment", index=["all", "all", 1]),
             ConstraintTerm(variable="transfer_investment", index=["all", 1, 2]),
             ConstraintTerm(variable="load_shed", index=[1, "all"]),
             ConstraintTerm(variable="curtailment", index=[1, "all"])]
    a = _make_system_config(name="A").model_copy(update={"buses": buses})
    b = _make_system_config(name="B").model_copy(update={"custom_constraints": [_cc(terms=terms)]})
    systems = {"A": a, "B": b}
    _, merged, _ = Orchestrator._merge_systems(_make_esfex_config(
        a, systems=systems, meta_network=MetaNetworkConfig(systems=list(systems))))
    (constraint,) = merged.custom_constraints
    assert [t.index for t in constraint.terms] == [
        ["all", "all", 4], ["all", 4, 5], [4, "all"], [3, "all"]]


@pytest.mark.julia
def test_a_run_builds_the_battery_technology_that_the_constraint_names(tmp_path):
    import sys

    import numpy as np

    sys.path.insert(0, "tests")
    from test_runner import _make_esfex_config, _make_generator
    from test_zones import _make_battery_technology, _make_system_config

    from esfex.config.schema import PenaltiesConfig, TemporalConfig
    from esfex.runner import Orchestrator

    np.savetxt(tmp_path / "demand.csv", np.full((8760, 2), 30.0), delimiter=",")
    system = _make_system_config(
        num_nodes=2,
        generators={"diesel": _make_generator("Diesel", "Non-renewable", "Diesel", [100.0, 100.0],
                                              fuel_cost=[200.0] * 2, min_power=[0.0] * 2)},
        battery_technologies={k: _make_battery_technology(k, 2) for k in ("lead", "li_ion")})

    def at_least(variable, tech, rhs):
        return _bat_cc(variable, tech, name=f"{variable}_{tech}", sense=">=", rhs=rhs)

    system = system.model_copy(update={
        "demand_path": str(tmp_path / "demand.csv"), "penalties": PenaltiesConfig(),
        "custom_constraints": [at_least("bat_tech_power_investment", "li_ion", 7.0),
                               at_least("bat_tech_capacity_investment", 1, 12.0)]})
    cfg = _make_esfex_config(system, simulation_mode="development", temporal=TemporalConfig(
        resolution_hours=24, rolling_horizon_hours=720, overlap_hours=0))
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    orch.run(years=1, master_only=True)
    (built,) = orch._master_plan[0].values()
    total = {kind: sum(v for k, v in built.items() if k.startswith(f"bat_tech_investment_{kind}_"))
             for kind in ("power_1", "capacity_0")}
    assert total == {"power_1": pytest.approx(7.0), "capacity_0": pytest.approx(12.0)}


# ── Round-trip through the Pydantic model (YAML/.esfexp safe) ───────────────

def test_model_dump_round_trip():
    c = _cc()
    dumped = c.model_dump()
    again = CustomConstraintConfig(**dumped)
    assert again.terms[0].index == ["GasCC", "all"]
    assert again == c


def test_system_config_carries_constraints():
    # custom_constraints rides on SystemConfig and survives model_dump/reload.
    from esfex.config.schema import NodeConfig
    sys = SystemConfig(
        name="s", nodes=NodeConfig(nodes_connections=[]),
        custom_constraints=[_cc()],
    )
    d = sys.model_dump()
    assert d["custom_constraints"][0]["name"] == "cap_gen"
    assert SystemConfig(**d).custom_constraints[0].rhs == 80.0
