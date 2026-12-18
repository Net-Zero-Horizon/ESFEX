"""Build limits of the candidates in the configuration.

The master decides a candidate once per node with room for it (a limit
above 0); a node at 0 has no build. A limit below 0 made the master
infeasible on the bound of the build; the configuration now rejects it.
The per-node model is tested in ``src/esfex/julia/test/runtests.jl``
("candidates are decided per node; its buses take fixed shares").
"""

import sys

import pytest
from pydantic import ValidationError

sys.path.insert(0, "tests")
from test_zones import _make_battery_technology, _make_technology  # noqa: E402


def test_technology_limit_below_zero_is_rejected():
    tech = _make_technology("PV", "Sun", 2)
    data = tech.model_dump(by_alias=True)
    assert tech.model_validate({**data, "invest_max_power": [0.0, 40.0]}
                               ).invest_max_power == [0.0, 40.0]
    with pytest.raises(ValidationError, match="invest_max_power cannot be negative"):
        tech.model_validate({**data, "invest_max_power": [40.0, -1.0]})


@pytest.mark.parametrize("field", ["invest_max_power", "invest_max_capacity"])
def test_battery_technology_limit_below_zero_is_rejected(field):
    bt = _make_battery_technology("li", 2)
    data = bt.model_dump(by_alias=True)
    assert getattr(bt.model_validate({**data, field: [0.0, 5.0]}), field) == [0.0, 5.0]
    with pytest.raises(ValidationError, match=f"{field} cannot be negative"):
        bt.model_validate({**data, field: [5.0, -1.0]})
