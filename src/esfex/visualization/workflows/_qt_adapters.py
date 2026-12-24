"""The regional analyses of windrex and solarex on a thread with Qt signals."""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QThread, Signal


class _AnalysisThread(QThread):
    """Runs the analyzer that :meth:`_make` builds."""

    progress = Signal(int, str)
    finished = Signal(object)
    error = Signal(str)

    def __init__(self, bounds, config, mcda_config, transmission_lines=None,
                 parent=None, polygon=None):
        super().__init__(parent)
        self._bounds = bounds
        self._config = config
        self._mcda_config = mcda_config
        self._transmission_lines = transmission_lines
        self._polygon = polygon
        self._analyzer = None
        self._cancelled = False

    def _make(self, polygon):
        raise NotImplementedError

    def run(self):
        from esfex.visualization.workflows.geo_domain import domain_shapely

        try:
            self._analyzer = self._make(
                domain_shapely(self._polygon) if self._polygon else None)
            if self._cancelled:
                return
            result = self._analyzer.run(
                on_progress=lambda percent, message: self.progress.emit(percent, message))
        except Exception as exc:
            self.error.emit(str(exc))
        else:
            if not self._cancelled:
                self.finished.emit(result)

    def cancel(self):
        self._cancelled = True
        if self._analyzer is not None:
            self._analyzer.cancel()


class QtWindAnalyzer(_AnalysisThread):
    """windrex's regional analysis."""

    def _make(self, polygon):
        from windrex import WindAnalyzer

        return WindAnalyzer(
            replace(self._config, bounds=self._bounds, mcda=self._mcda_config),
            transmission_lines=self._transmission_lines, polygon=polygon)


class QtSolarPVAnalyzer(_AnalysisThread):
    """solarex's regional analysis."""

    def _make(self, polygon):
        from solarex import SolarPVAnalyzer

        return SolarPVAnalyzer(self._bounds, self._config, self._mcda_config,
                               self._transmission_lines, polygon=polygon)
