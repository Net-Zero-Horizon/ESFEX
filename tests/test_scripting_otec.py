"""``esfex.workflows.otec_capacity_factors``.

It called ``compute_daily_cf(data, gross_power_kw)``, but that function
takes the nominal capacity factor and the design temperature difference:
TypeError on every call.
"""

import os

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from esfex.models.otec_models import DailyOTECData, compute_daily_cf  # noqa: E402
from esfex.visualization.scripting_api import ESFEXAPI  # noqa: E402

T_WARM = [27.0, 28.0, 26.0, 29.0, 24.0]
T_COLD = [5.0, 5.0, 5.0, 5.0, 5.0]   # ΔT 22, 23, 21, 24, 19: median 22


def test_default_design_difference_is_the_median():
    cf = ESFEXAPI.workflows.otec_capacity_factors(T_WARM, T_COLD)
    expected = compute_daily_cf(
        DailyOTECData(timestamps=[""] * 5, t_warm=np.array(T_WARM),
                      t_cold=np.array(T_COLD)),
        0.914, 22.0)
    np.testing.assert_allclose(cf, expected)
    # The median day runs at the nominal capacity factor
    assert cf[0] == pytest.approx(0.914)


def test_given_nominal_and_design_difference():
    cf = ESFEXAPI.workflows.otec_capacity_factors(
        T_WARM, T_COLD, cf_nominal=0.8, delta_t_design=20.0)
    np.testing.assert_allclose(
        cf, 0.8 * np.clip(np.array([22, 23, 21, 24, 19]) / 20.0, 0.0, 1.2))
