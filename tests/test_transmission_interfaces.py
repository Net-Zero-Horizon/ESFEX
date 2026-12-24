"""Limits on the flow of a group of lines and transformers (``transmission_interfaces``)."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_inter_system_links import _config, _system  # noqa: E402
from test_lead_time import _nodes, _two_nodes  # noqa: E402
from test_runner import _make_esfex_config, _make_generator  # noqa: E402

from esfex.config.schema import (  # noqa: E402
    BusConfig,
    MasterProblemConfig,
    OutageWindow,
    SystemConfig,
    TemporalConfig,
    TransformerConfig,
    TransmissionInterfaceConfig,
    TransmissionLineGeo,
)
from esfex.runner import Orchestrator  # noqa: E402


def _line(line_id, i, j, mw, **kw):
    return TransmissionLineGeo(line_id=line_id, from_node=i, to_node=j, from_bus=i, to_bus=j,
                               capacity_mw=mw, reactance_pu=0.01, resistance_pu=0.0, **kw)


def _limit(lines, mw=120.0, reverse=50.0, name="Tie", **kw):
    return TransmissionInterfaceConfig(name=name, lines=lines, limit_mw=mw,
                                       reverse_limit_mw=reverse, **kw)


def _valid(system, **update):
    return SystemConfig(**{**{k: getattr(system, k) for k in type(system).model_fields
                              if k != "gui_layout"}, **update})


def test_what_it_names_must_exist():
    lines = [_line("a", 0, 1, 100.0), _line("b", 1, 0, 100.0), _line("c", 0, 1, 10.0),
             _line("c", 0, 1, 10.0)]
    base = _system("A")

    def check(*interfaces):
        return _valid(base, transmission_lines_geo=lines, transmission_interfaces=interfaces)

    # b goes the other way: against its own direction it adds to a's
    assert check(_limit({"a": 1, "b": -1})).transmission_interfaces[0].reverse_mw == 50.0
    assert check(_limit({"a": 1}, reverse=None)).transmission_interfaces[0].reverse_mw == 120.0
    for bad, why in ((_limit({"x": 1}), "no line named 'x'"), (_limit({}), "no lines"),
                     (_limit({"c": 1}), "2 lines named 'c'"),
                     (_limit({"a": 1}, transformers={"T": 1}), "no transformer named 'T'")):
        with pytest.raises(ValueError, match=why):
            check(bad)
    with pytest.raises(ValueError, match="two interfaces"):
        check(_limit({"a": 1}), _limit({"b": 1}))


def _area_system(name="A", outages=()):
    """Nodes 0 and 1 of two buses each: lines a and b between them, b drawn
    backwards, a third one t that no interface names, a line inside node 0
    and a transformer inside node 1."""
    buses = [BusConfig(bus_id=f"b{k}", parent_node=k // 2, demand_fraction=0.5) for k in range(4)]
    lines = [_line("a", 0, 2, 100.0), _line("b", 3, 1, 60.0), _line("t", 0, 3, 40.0),
             _line("in", 0, 1, 30.0), _line("dc", 0, 2, 25.0, current_type="DC")]
    return _system(name, buses=buses, outage_schedule=list(outages),
                   transmission_lines_geo=[ln.model_copy(update=dict(
                       from_node=ln.from_node // 2, to_node=ln.to_node // 2)) for ln in lines],
                   transformers=[TransformerConfig(
                       name="T", from_node=1, to_node=1, from_bus=2, to_bus=3,
                       from_voltage_kv=220, to_voltage_kv=110, rated_power_mva=80.0)])


def test_the_master_sees_it_on_its_node_links():
    def merged(interface):
        s = _area_system().model_copy(update=dict(transmission_interfaces=[interface]))
        master, operation, _ = Orchestrator._merge_systems(_make_esfex_config(s))
        assert [i.lines for i in operation.transmission_interfaces] == [interface.lines]
        return [(i.lines, i.transformers, i.limit_mw, i.reverse_mw)
                for i in master.transmission_interfaces]

    # All the AC branches between the two nodes: the link has the limits
    every = {"a": 1, "b": -1, "t": 1}
    assert merged(_limit(every)) == [({"node_link_0_1": 1}, {}, 120.0, 50.0)]
    # The other way round, with the DC line, which is a link apart
    assert merged(_limit({**{k: -v for k, v in every.items()}, "dc": -1})) == [
        ({"node_link_0_1": -1, "node_link_dc_0_1": -1}, {}, 120.0, 50.0)]
    # What it does not name may carry its 40 MW besides; what is inside a
    # node (30 MW, 80 MVA) is nothing the master sees
    assert merged(_limit({"a": 1, "b": -1})) == [({"node_link_0_1": 1}, {}, 160.0, 90.0)]
    assert merged(_limit({**every, "in": 1}, transformers={"T": 1})) == [
        ({"node_link_0_1": 1}, {}, 230.0, 160.0)]
    assert merged(_limit({"in": 1})) == []
    with pytest.raises(ValueError, match="'Tie': its branches between nodes 0 and 1 count"):
        merged(_limit({"a": 1, "t": -1}))


def test_two_systems_with_the_same_line_ids():
    """Every system of a project may have a line 'a': an outage of one cut the
    other's too."""
    def window(kind, element):
        return OutageWindow(element_type=kind, element_id=element, start_hour=0, end_hour=5)

    a = _area_system("A", [window("line", "a"), window("transformer", "T")]).model_copy(
        update=dict(transmission_interfaces=[_limit({"a": 1}, transformers={"T": -1})]))
    b = _area_system("B").model_copy(update=dict(transmission_lines_geo=[
        _line("a", 0, 2, 100.0), _line("own", 0, 2, 100.0)]))
    _, merged, _ = Orchestrator._merge_systems(_config([], a, b))
    assert [ln.line_id for ln in merged.transmission_lines_geo] == [
        "A__a", "b", "t", "in", "dc", "B__a", "own"]
    assert [t.name for t in merged.transformers] == ["A__T", "B__T"]
    assert [o.element_id for o in merged.outage_schedule] == ["A__a", "A__T"]
    (tie,) = merged.transmission_interfaces
    assert (tie.name, tie.lines, tie.transformers) == ("A__Tie", {"A__a": 1}, {"A__T": -1})


def test_the_network_reduction_leaves_its_branches_alone():
    from esfex.topology import reduce_network

    # b1 only passes power on, and two of the lines after it are parallel
    buses = [BusConfig(bus_id=f"b{k}", parent_node=min(k, 1), role=role, demand_fraction=share)
             for k, (role, share) in enumerate((("load", 1.0), ("connection", 0.0),
                                                ("load", 1.0)))]
    lines = [_line("a", 0, 1, 100.0), _line("b", 1, 2, 60.0), _line("c", 1, 2, 60.0)]
    s = _valid(_system("A"), buses=buses, transmission_lines_geo=lines)
    small, _ = reduce_network(s)
    assert len(small.buses) == 2 and len(small.transmission_lines_geo) == 1
    s = _valid(s, transmission_interfaces=[_limit({"b": 1})])
    small, _ = reduce_network(s)
    assert "b" in {ln.line_id for ln in small.transmission_lines_geo}
    assert len(small.buses) == 3 and small.transmission_interfaces == s.transmission_interfaces


@pytest.mark.julia
@pytest.mark.parametrize("mode", ["perfect_foresight", "myopic"])
def test_it_holds_and_grows_with_what_is_built(tmp_path, mode):
    """200 MW of load at node 1 and cheap power at node 0, joined by two lines
    of 100 MW that may carry 120 together. The master may add 40 MW."""
    def gen(name, power, cost):
        return {name: _make_generator(name, "Non-renewable", name, power).model_copy(
            update=dict(min_power=[0.0, 0.0], fuel_cost=[cost, cost]))}

    np.savetxt(tmp_path / "load.csv", np.tile([0.0, 200.0], (8760, 1)), delimiter=",")

    def cheap_mw(room, reverse_drawn=False, interfaces=True):
        # Drawn from node 1 to node 0 the lines count against their direction
        ends, sign = ((1, 0), -1) if reverse_drawn else ((0, 1), 1)
        s = _two_nodes(
            "A", {**gen("Cheap", [300.0, 0.0], 10.0), **gen("Dear", [0.0, 300.0], 200.0)},
            nodes=_nodes([0, 0], (room, room)).model_copy(
                update=dict(nodes_connections=[0.0, 200.0, 200.0, 0.0])),
            demand_path=str(tmp_path / "load.csv"),
            transmission_lines_geo=[_line(k, *ends, 100.0) for k in "ab"],
            transmission_interfaces=[_limit({"a": sign, "b": sign})] if interfaces else [])
        orch = Orchestrator(_make_esfex_config(
            s, simulation_mode="development",
            master_problem=MasterProblemConfig(representative_days=1, planning_mode=mode),
            temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                    overlap_hours=0)),
            output_dir=tmp_path / f"{room}{reverse_drawn}{interfaces}")
        results = orch.run(years=2, start_year=2025, keep_arrays=True)
        k = next(i for i, n in enumerate(orch._gen_names) if n.endswith("Cheap"))
        limits = [(i.limit_mw, i.reverse_mw) for i in orch.primary_system.transmission_interfaces]
        return [float(np.nansum(r.gen_output[k])) / r.gen_output.shape[2] for r in results], limits

    assert cheap_mw(0.0)[0] == pytest.approx([120.0, 120.0], abs=0.1)
    assert cheap_mw(0.0, reverse_drawn=True)[0] == pytest.approx([120.0, 120.0], abs=0.1)
    mw, limits = cheap_mw(40.0)
    assert mw == pytest.approx([160.0, 160.0], abs=0.1)
    assert limits == [pytest.approx((160.0, 90.0), abs=0.1)]


def test_benders_refuses_it(tmp_path):
    s = _area_system().model_copy(update=dict(transmission_interfaces=[_limit({"a": 1})]))
    orch = Orchestrator(_make_esfex_config(
        s, simulation_mode="development", master_problem=MasterProblemConfig(
            solver_method="benders")), output_dir=tmp_path)
    with pytest.raises(ValueError, match="transmission_interfaces: the Benders master"):
        orch.run(years=1, start_year=2025)


# ── Studio ────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("qapp")
class TestStudio:
    def _state(self, **update):
        from esfex.visualization.data.serializer import config_to_gui_states

        cfg = _make_esfex_config(_area_system().model_copy(update=update))
        states = config_to_gui_states(cfg)
        return cfg, states, next(iter(states.values()))

    def _saved(self, cfg, states, tmp_path):
        from esfex.config import load_config
        from esfex.visualization.data.serializer import config_to_global_settings, gui_state_to_yaml

        out = tmp_path / "s.yaml"
        gui_state_to_yaml(states, cfg, out, global_settings=config_to_global_settings(cfg))
        return next(iter(load_config(out).systems.values()))

    def test_a_project_keeps_the_groups(self, tmp_path, caplog):
        groups = [_limit({"a": 1, "b": -1}, transformers={"T": -1}, reverse=None),
                  _limit({"t": 1}, name="One line")]
        cfg, states, state = self._state(transmission_interfaces=groups)
        assert self._saved(cfg, states, tmp_path).transmission_interfaces == groups
        # A line deleted on the map leaves its group, and an empty group goes
        state.transmission_lines = [ln for ln in state.transmission_lines
                                    if ln.line_id not in ("b", "t")]
        saved = self._saved(cfg, states, tmp_path).transmission_interfaces
        assert [(i.name, i.lines) for i in saved] == [("Tie", {"a": 1})]
        assert "line 't' is not in the system" in caplog.text

    def test_deleting_the_last_one_is_saved(self, tmp_path):
        from esfex.config.schema import CustomConstraintConfig

        cfg, states, state = self._state(
            transmission_interfaces=[_limit({"a": 1})],
            custom_constraints=[CustomConstraintConfig(
                name="cap", rhs=1.0, terms=[dict(variable="gen_output", index=["all"])])],
            outage_schedule=[OutageWindow(element_type="line", element_id="a",
                                          start_hour=0, end_hour=5)])
        for name in ("transmission_interfaces", "custom_constraints", "outage_schedule"):
            assert len(getattr(state, name)) == 1
            setattr(state, name, [])
        saved = self._saved(cfg, states, tmp_path)
        assert not (saved.transmission_interfaces or saved.custom_constraints
                    or saved.outage_schedule)

    def test_the_dialog(self):
        from esfex.visualization.panels.transmission_interfaces_dialog import (
            TransmissionInterfacesDialog,
            _InterfaceEditor,
        )

        _, _, state = self._state(transmission_interfaces=[_limit({"a": 1, "b": -1})])
        dlg = TransmissionInterfacesDialog(state)
        assert dlg._table.item(0, 1).text() == "a, b"
        assert set(dlg._branches) == {("line", k) for k in ("a", "b", "t", "in", "dc")} | {
            ("transformer", "T")}
        ed = dlg._editor(0)
        assert ed.problem() is None and ed.get() == state.transmission_interfaces[0]
        ed._choice.setCurrentIndex(ed._choice.findText(ed._label(("transformer", "T"))))
        ed._add_chosen()
        ed._add_chosen()                                   # once
        ed._same.setChecked(True)
        assert ed.get().transformers == {"T": 1} and ed.get().reverse_limit_mw is None
        ed._table.cellWidget(0, 1).setCurrentIndex(1)       # a against b
        assert ed.problem()
        new = _InterfaceEditor(None, dlg._branches, dlg._nodes, {"Tie"})
        assert new.problem()                               # no name
        new._name.setText("Tie")
        assert new.problem()                               # taken
        new._name.setText("Other")
        assert new.problem()                               # empty
        new._add_member(("line", "t"), -1)
        assert new.problem() is None
        assert new.get().lines == {"t": -1} and new.get().reverse_limit_mw is None
