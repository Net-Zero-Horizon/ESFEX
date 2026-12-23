"""The inter-system link form edits the fuel of a fuel-route link.

It had no fuel field, so a fuel route drawn between two systems could never
say what it carries.
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from esfex.visualization.data.gui_model import EndpointRef, GuiFuel, GuiModel  # noqa: E402
from esfex.visualization.panels.inter_system_link_form import InterSystemLinkForm  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_fuel_row_only_for_fuel_routes(qapp):
    model = GuiModel()
    model.state.name = "A"
    model.state.fuels["Diesel"] = GuiFuel(fuel_id="Diesel", name="Diesel")
    fuel_id = model.add_inter_system_link("fuel_route", "A", "B", 0, 0)
    line_id = model.add_inter_system_link("transmission", "A", "B", 1, 0, capacity_mw=50.0)
    form = InterSystemLinkForm(model)
    layout = form._props_layout

    form.load_element(fuel_id)
    assert layout.isRowVisible(form._fuel)
    assert [form._fuel.itemText(i) for i in range(form._fuel.count())] == ["Diesel"]
    form._fuel.setCurrentText("Diesel")
    assert model.inter_system_links[0].fuel == "Diesel"

    form.load_element(line_id)
    assert not layout.isRowVisible(form._fuel)
    assert model.inter_system_links[1].fuel == ""


def test_the_current_type_between_ac_buses_is_the_users(qapp):
    """An HVDC link includes its converters, so it may join two AC buses.
    The form copied the type of the first bus over the link's each time it
    was opened. A DC bus still makes the link DC."""
    from types import SimpleNamespace

    from PySide6.QtWidgets import QWidget

    from esfex.visualization.main_window import MainWindow

    model = GuiModel()
    model.state.name = "A"
    ac = model.add_bus(parent_node=0, name="a", voltage_kv=220.0, frequency_hz=60.0)
    dc = model.add_bus(parent_node=0, name="d", voltage_kv=400.0, current_type="DC")
    link_id = model.add_inter_system_link("transmission", "A", "B", 0, 0, capacity_mw=50.0)
    link = model.inter_system_links[0]
    link.from_endpoint = EndpointRef("bus", ac)

    class Window(QWidget):
        _propagate_islink_bus_properties = MainWindow._propagate_islink_bus_properties

    win = Window()
    win.model, win._current_system_name = model, "A"
    win._all_states = {"A": model.state, "B": SimpleNamespace(buses={}, nodes=[], fuels={})}
    form = InterSystemLinkForm(model, win)

    form.load_element(link_id)
    assert (link.current_type, link.frequency_hz, link.voltage_kv) == ("AC", 60.0, 220.0)
    form._current_type.setCurrentIndex(form._current_type.findData("DC"))
    assert (link.current_type, link.frequency_hz) == ("DC", 0.0)
    form.load_element(link_id)
    assert link.current_type == "DC"
    form._current_type.setCurrentIndex(form._current_type.findData("AC"))
    assert (link.current_type, link.frequency_hz) == ("AC", 60.0)

    link.from_endpoint = EndpointRef("bus", dc)
    form.load_element(link_id)
    assert (link.current_type, link.frequency_hz) == ("DC", 0.0)
    form._current_type.setCurrentIndex(form._current_type.findData("AC"))
    assert link.current_type == "DC"
