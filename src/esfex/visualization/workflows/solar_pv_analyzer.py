"""solarex's regional PV analysis with the panel of the Solar PV workflow.

solarex computes the capacity factor of each cell from the radiation on the
horizontal plane; here each cell takes the one of the panel that the workflow
configures (:mod:`esfex.plugins.availability_generator.solar_panel`), the same
as the hourly profiles of the later steps.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
from shapely import contains_xy
from solarex import SolarPVAnalyzer

from esfex.plugins.availability_generator.solar_panel import (
    panel_cf,
    panel_orientation,
)
from esfex.visualization.workflows._qt_adapters import QtSolarPVAnalyzer
from esfex.visualization.workflows.geo_domain import domain_shapely


def panel_params(cfg) -> dict:
    """Module and orientation of the workflow's configuration as
    ``solar_panel.panel_cf`` takes them (tilt and azimuth None: the default)."""
    custom = cfg.orientation == "custom"
    return {
        "efficiency": cfg.module_efficiency,
        "gamma_pmax": cfg.module_gamma_pmax,
        "t_noct": cfg.module_t_noct,
        "tilt": cfg.tilt if custom else None,
        "azimuth": cfg.azimuth if custom else None,
        "tracking": cfg.tracking,
    }


class PanelAnalyzer(SolarPVAnalyzer):
    """The regional analysis for a panel, inside a polygon if one is given
    (a list of ``(lat, lon)`` or several rings)."""

    def __init__(self, bounds, solar_config, mcda_config,
                 transmission_lines=None, polygon=None):
        self._polygon = polygon or []
        self._panel = panel_params(solar_config)
        if solar_config.data_source == "era5_atlite":
            # atlite does the transposition: one orientation for the domain
            tilt, azimuth = panel_orientation(
                (bounds[0] + bounds[2]) / 2, self._panel["tilt"], self._panel["azimuth"])
            solar_config = replace(
                solar_config, orientation="custom", tilt=tilt, azimuth=azimuth)
        super().__init__(bounds, solar_config, mcda_config, transmission_lines)

    def _compute_capacity_factors(self, _progress):
        mean_cf, ghi, lats, lons = super()._compute_capacity_factors(_progress)
        if self._cancelled or mean_cf.size == 0:
            return mean_cf, ghi, lats, lons
        cfg = self.solar_config
        for (lat, lon), data in self._hourly_data.items():
            i, j = int(np.argmin(abs(lats - lat))), int(np.argmin(abs(lons - lon)))
            mean_cf[i, j] = panel_cf(
                data.ghi, data.temperature, lat, lon, cfg.year, cfg.data_source,
                stamps=data.timestamps, **self._panel).mean()
        if self._polygon:
            domain = domain_shapely(self._polygon)
            x, y = np.meshgrid(lons, lats)
            # solarex leaves out the cells without a capacity factor
            mean_cf = np.where(contains_xy(domain, x, y), mean_cf, np.nan)
        return mean_cf, ghi, lats, lons


class QtPanelAnalyzer(QtSolarPVAnalyzer):
    """:class:`PanelAnalyzer` on a thread with Qt signals."""

    def __init__(self, bounds, solar_config, mcda_config,
                 transmission_lines=None, parent=None, polygon=None):
        super().__init__(bounds, solar_config, mcda_config, transmission_lines, parent)
        self._polygon = polygon

    def run(self):
        try:
            self._analyzer = PanelAnalyzer(
                self._bounds, self._solar_config, self._mcda_config,
                self._transmission_lines, polygon=self._polygon)
            self.finished.emit(self._analyzer.run(
                on_progress=lambda p, m: self.progress.emit(p, m)))
        except Exception as e:
            self.error.emit(str(e))
