"""Every row of the master has a name, and its binding report knows its family.

The power balance, the line capacities, the limits of the existing units, the
line losses and the master's start-up relaxation were built without a name, so
the master's binding report put them all in one family ``unnamed`` (1.21 M of
the 1.97 M rows of a Cuba master): it could not say whether a line or a
balance bound. Each row now has a name after the constraint catalogue, in
the master and in the dispatch, which share the functions that build them.

On a master's representative day those functions end every name in the
day's ``_y{y}_d{d}``, as the master's own rows: without it, a
perfect-foresight master's report put the days' rows (58 % of a 2-year
master's) in the group ``all`` instead of their year, and each name came
back once per day.
"""

import re
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import (  # noqa: E402
    _make_battery,
    _make_battery_technology,
    _make_system_config,
    _make_technology,
)

import esfex  # noqa: E402
from esfex.config.schema import (  # noqa: E402
    BusConfig,
    MasterProblemConfig,
    PenaltiesConfig,
    TemporalConfig,
    TransmissionLineGeo,
)

JULIA_SRC = Path(esfex.__file__).parent / "julia" / "src"
# Not the dispatch or the master: the OPF benchmarks
OTHER_MODELS = {"acopf_benchmark.jl", "dcopf_benchmark.jl"}


def _rows_without_a_name(text):
    """``(line, function)`` of each ``@constraint`` call of *text* without a
    name (no ``base_name``, no named container)."""
    lines = text.split("\n")
    found, i = [], 0
    while i < len(lines):
        if not re.search(r"@constraints?\(", lines[i]) or lines[i].lstrip().startswith("#"):
            i += 1
            continue
        call, depth, j = "", 0, i
        while True:
            call += lines[j] + "\n"
            depth += lines[j].count("(") - lines[j].count(")")
            if depth <= 0:
                break
            j += 1
        named = ("base_name" in call or "@constraints(" in call
                 or re.search(r"@constraint\(\s*\w+\s*,\s*[A-Za-z_]\w*\s*(\[[^\]]*\])?\s*,",
                              call))
        if not named:
            fn = next((ln for ln in reversed(lines[:i + 1]) if ln.startswith("function ")), "")
            found.append((i + 1, fn[len("function "):].split("(")[0]))
        i = j + 1
    return found


def test_the_finder_sees_a_row_without_a_name():
    text = ("function f!(m)\n    @constraint(m, x[1] <= 2)\n"
            "    @constraint(m, x[2] <= 2, base_name = \"cap\")\n"
            "    @constraint(m, lim[t=1:2], x[t] <= 1)\nend\n")
    assert _rows_without_a_name(text) == [(2, "f!")]


def test_no_row_of_the_dispatch_or_the_master_is_built_without_a_name():
    found = [f"{path.name}:{line} ({fn})"
             for path in sorted(JULIA_SRC.glob("*.jl")) if path.name not in OTHER_MODELS
             for line, fn in _rows_without_a_name(path.read_text(encoding="utf-8"))]
    assert found == []


def _config(tmp_path):
    """Two nodes and three buses, a ramping diesel with start-ups, an
    existing battery, and the candidates."""
    diesel = _make_generator("Diesel", "Non-renewable", "Diesel", [50.0, 0.0],
                             initial_age=[3, 0], degradation_rate=[0.0, 0.0],
                             fuel_cost=[300.0, 0.0], ramp_up=[0.3, 0.3],
                             ramp_down=[0.3, 0.3], min_power=[0.2, 0.2],
                             start_up_cost=[500.0, 0.0])
    bess = _make_battery("BESS", 2).model_copy(update=dict(
        rated_power=[10.0, 0.0], capacity=[40.0, 0.0], MaxChargePower=[10.0, 0.0],
        MaxDischargePower=[10.0, 0.0], ramp_up=[0.1, 0.1], ramp_down=[0.1, 0.1],
        invest_max_power=[0.0, 0.0], invest_max_capacity=[0.0, 0.0]))
    sysc = _make_system_config(
        num_nodes=2, coords=[(21.0, -80.0), (21.0, -79.0)],
        generators={"diesel": diesel}, batteries={"bess": bess},
        technologies={"gas_new": _make_technology(
            "Gas CC", "Gas", 2, tech_type="Non-renewable", invest_cost=200000.0,
            invest_max_power=500.0).model_copy(update={"fuel_cost": [40.0, 40.0]})},
        battery_technologies={"li": _make_battery_technology("Li-ion", 2)},
        buses=[BusConfig(bus_id="b0", parent_node=0, demand_fraction=1.0),
               BusConfig(bus_id="b1", parent_node=1, demand_fraction=1.0),
               BusConfig(bus_id="b2", parent_node=1, demand_fraction=0.0,
                         role="connection")])
    path = tmp_path / "demand.csv"
    np.savetxt(path, np.full((8760, 2), 30.0), delimiter=",")
    sysc = sysc.model_copy(update=dict(
        name="Island", demand_path=str(path),
        nodes=sysc.nodes.model_copy(update={"nodes_connections": [0.0, 40.0, 40.0, 0.0]}),
        penalties=PenaltiesConfig(loss_of_load=10000.0),
        target_re_penetration=0.0, min_annual_increment=0.0,
        transmission_lines_geo=[
            TransmissionLineGeo(line_id="l01", from_node=0, to_node=1, from_bus=0,
                                to_bus=1, capacity_mw=20.0),
            TransmissionLineGeo(line_id="l12", from_node=1, to_node=1, from_bus=1,
                                to_bus=2, capacity_mw=20.0),
            TransmissionLineGeo(line_id="l02", from_node=0, to_node=1, from_bus=0,
                                to_bus=2, capacity_mw=20.0)]))
    return _make_esfex_config(
        sysc, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=6, rolling_horizon_hours=720,
                                overlap_hours=0),
        master_problem=MasterProblemConfig(planning_mode="perfect_foresight",
                                           use_uc_in_dispatch=True))


@pytest.fixture(scope="module")
def solved_master(tmp_path_factory):
    from esfex.bridge.adapters import MasterProblemAdapter
    from esfex.bridge.julia_setup import get_julia
    from esfex.runner import Orchestrator

    tmp_path = tmp_path_factory.mktemp("names")
    seen = []
    solve = MasterProblemAdapter.solve

    def keep(self, *args, **kwargs):
        # Every row the master can hold: the line limits that wait for a
        # flow to pass them (none does here) are written before the solve
        get_julia().seval("ESFEX.write_waiting_line_limits!")(self._jl_model)
        seen.append(self)
        return solve(self, *args, **kwargs)

    MasterProblemAdapter.solve = keep
    try:
        Orchestrator(_config(tmp_path), output_dir=tmp_path / "out").run(
            years=2, master_only=True)
    finally:
        MasterProblemAdapter.solve = solve
    (master,) = seen
    return master


@pytest.mark.julia
def test_every_row_has_a_name(solved_master):
    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    unnamed = jl.seval("""m -> begin
        n = 0; kinds = Set{String}()
        for (F, S) in JuMP.list_of_constraint_types(m)
            F == JuMP.VariableRef && continue
            for c in JuMP.all_constraints(m, F, S)
                isempty(JuMP.name(c)) || continue
                n += 1
                push!(kinds, string(JuMP.constraint_object(c).func))
            end
        end
        (n, collect(kinds)[1:min(end, 5)])
    end""")(solved_master._jl_model)
    assert int(unnamed[0]) == 0, list(unnamed[1])


@pytest.mark.julia
def test_the_binding_report_names_the_network_and_unit_families(solved_master):
    groups = solved_master.diagnostics()
    families = {r["family"] for g in groups.values() for r in g["binding"]}
    assert "unnamed" not in families
    assert {"power_balance", "line_capacity", "gen_capacity", "gen_ramp",
            "master_commitment", "battery_power", "battery_energy", "battery_soc",
            "storage_ramp"} <= families


@pytest.mark.julia
def test_every_row_of_a_master_day_carries_its_year_and_day(solved_master):
    """Only the rows over the whole horizon (the cumulative build limits)
    have no year, and no row name is used twice."""
    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    kinds, dup = jl.seval("""m -> begin
        kinds = Set{String}(); seen = Set{String}(); dup = String[]
        for (F, S) in JuMP.list_of_constraint_types(m)
            F == JuMP.VariableRef && continue
            for c in JuMP.all_constraints(m, F, S)
                nm = JuMP.name(c)
                nm in seen ? push!(dup, nm) : push!(seen, nm)
                ESFEX.name_year(nm) == 0 || continue
                push!(kinds, ESFEX.constraint_family(nm, ESFEX.CONSTRAINT_FAMILY_INDEX).kind)
            end
        end
        (collect(kinds), dup[1:min(end, 5)])
    end""")(solved_master._jl_model)
    assert set(kinds) <= {"build_limit"}
    assert list(dup) == []


@pytest.mark.julia
def test_the_binding_report_puts_a_day_s_rows_in_its_year(solved_master):
    groups = solved_master.diagnostics()
    assert {r["kind"] for r in groups["all"]["binding"]} <= {"build_limit"}
    years = [g for k, g in groups.items() if k != "all"]
    assert len(years) == 2
    for g in years:
        assert {"power_balance", "line_capacity", "gen_capacity", "battery_power",
                "storage_ramp"} <= {r["family"] for r in g["binding"]}


@pytest.mark.julia
def test_the_dispatch_names_carry_no_suffix():
    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    assert str(jl.seval('ESFEX.name_suffix((mode = "economic_dispatch",))')) == ""
    assert str(jl.seval('ESFEX.name_suffix((name_suffix = "_y2_d3",))')) == "_y2_d3"
