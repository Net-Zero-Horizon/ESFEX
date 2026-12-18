"""A run says once that an RE target shortfall is priced at the default.

``penalties.fre_penetration_loss`` of 0 or less means the default price, in
the master and in the dispatch. The dispatch warned "fre_penetration_penalty
not configured" every time it built a window: hundreds of lines per year for
a value the configuration does give.
"""

import logging
import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_system_config  # noqa: E402

from esfex.config.schema import PenaltiesConfig, TemporalConfig  # noqa: E402
from esfex.runner import DEFAULT_RE_SHORTFALL_PRICE, Orchestrator  # noqa: E402


def _orchestrator(tmp_path, price, target=0.8, mode="development"):
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(8760, 50.0))
    system = _make_system_config(num_nodes=1).model_copy(update={
        "demand_path": str(demand), "target_re_penetration": target,
        "penalties": PenaltiesConfig(fre_penetration_loss=price)})
    cfg = _make_esfex_config(system, simulation_mode=mode,
                             temporal=TemporalConfig(resolution_hours=1))
    return Orchestrator(cfg, output_dir=tmp_path / "out")


def _notes(caplog):
    return [r.getMessage() for r in caplog.records
            if "fre_penetration_loss" in r.getMessage()]


def test_zero_price_is_said_with_the_price_used(tmp_path, caplog):
    orch = _orchestrator(tmp_path, 0.0)
    with caplog.at_level(logging.WARNING, logger="esfex.runner"):
        orch._log_re_shortfall_price()
    assert _notes(caplog) == [
        "penalties.fre_penetration_loss is 0: a MWh missing from the RE target costs "
        "the default, 100 $/MWh, in the master and in the dispatch"]


@pytest.mark.parametrize("price, target, mode", [
    (250.0, 0.8, "development"),          # a price is configured
    (0.0, 0.0, "development"),            # no RE target
    (0.0, 0.8, "economic_dispatch"),      # no master: no RE target row
])
def test_nothing_to_say(tmp_path, caplog, price, target, mode):
    orch = _orchestrator(tmp_path, price, target, mode)
    with caplog.at_level(logging.WARNING, logger="esfex.runner"):
        orch._log_re_shortfall_price()
    assert _notes(caplog) == []


def test_a_run_says_it_once(tmp_path, caplog, monkeypatch):
    class AtMaster(Exception):
        pass

    def master(self, *args, **kwargs):
        raise AtMaster

    monkeypatch.setattr(Orchestrator, "_solve_master_problem", master)
    orch = _orchestrator(tmp_path, 0.0)
    with caplog.at_level(logging.WARNING, logger="esfex.runner"), pytest.raises(AtMaster):
        orch.run(years=2)
    assert len(_notes(caplog)) == 1


@pytest.mark.julia
def test_the_price_is_julias_default():
    from esfex.bridge.julia_setup import get_esfex_module

    esfex = get_esfex_module()
    assert float(esfex.DEFAULT_RE_SHORTFALL_PENALTY) == DEFAULT_RE_SHORTFALL_PRICE
    assert float(esfex.re_shortfall_penalty(0.0)) == DEFAULT_RE_SHORTFALL_PRICE
    assert float(esfex.re_shortfall_penalty(250.0)) == 250.0
