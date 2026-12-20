"""Additive coverage tests for esfex.models.hazard_assessment.

This file complements tests/test_hazard_assessment_cov.py by exercising the
download-backed code paths *with mocked transports*, so the real parsing and
caching branches execute without touching live endpoints (the other hazard
sources are in tests/test_hazard_sources.py). It also fills in a handful of
remaining pure-logic branches (copula fallback, screening classification,
scenario reduction edge cases, etc.).

Nothing here contacts the network: every fetcher is given a temp cache_dir
and its transport monkeypatched.  Assertions reflect the module's actual
observed behavior.
"""
from __future__ import annotations

import io
import urllib.request

import numpy as np
import pytest

from esfex.models import hazard_assessment as ha
from esfex.models.hazard_assessment import (
    CompositeRiskAssessment,
    FragilityLibrary,
    HazardDataError,
    HazardIntensityMap,
    NodeRiskProfile,
    ScenarioGenerator,
    ScreeningFetcher,
    SeismicFetcher,
    WildfireFetcher,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _FakeResp:
    """Context-manager stand-in for urllib.request.urlopen's return value."""

    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._payload


def _boom(*a, **k):
    raise OSError("down")


def _progress_collector():
    events: list[tuple[int, str]] = []
    return events, lambda pct, msg: events.append((pct, msg))


# ===========================================================================
# HazardFetcher caching (_save_cache / _load_cache round trip + bad json)
# ===========================================================================

def test_cache_roundtrip_and_corrupt(tmp_path):
    f = SeismicFetcher(cache_dir=str(tmp_path))
    f._save_cache("k1", {"a": 1})
    assert f._load_cache("k1") == {"a": 1}
    # Missing key returns None
    assert f._load_cache("nope") is None
    # Corrupt the cache file -> _load_cache swallows the error, returns None
    p = f._cache_path("k1")
    p.write_text("{ not json")
    assert f._load_cache("k1") is None


def test_base_fetcher_fetch_not_implemented():
    with pytest.raises(NotImplementedError):
        ha.HazardFetcher().fetch([(0.0, 0.0)])


# ===========================================================================
# WildfireFetcher — GFED5.1 burned area → annual burn probability
# ===========================================================================

def _gfed_files(directory, burned, cropland, burnable_km2, north_up=False):
    """A burned area archive and a burnable area file laid out as the real
    ones, on a grid of 4 x 8 cells. ``burned`` and ``cropland`` give the m2
    of each year, ``{year: array}``."""
    import zipfile

    import h5py

    n_lat = burnable_km2.shape[0]
    lat = -90.0 + (np.arange(n_lat) + 0.5) * 180.0 / n_lat

    def laid(values):
        return values[::-1] if north_up else values

    archive = directory / "burned.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for year, total in burned.items():
            monthly = np.zeros((12, *total.shape), dtype="float32")
            monthly[1] = monthly[7] = laid(total) / 2.0
            crop = np.zeros_like(monthly)
            crop[1] = laid(cropland[year])
            buffer = io.BytesIO()
            with h5py.File(buffer, "w") as f:
                f["lat"] = laid(lat)
                f["burned_area"] = monthly
                f.create_group("burned_area_partitioning")["BA_14_Cropland"] = crop
            z.writestr(f"GFED5.1_ecosystem_{year}.nc", buffer.getvalue())
            # the real archive carries these twins beside some files
            z.writestr(f"__MACOSX/._GFED5.1_ecosystem_{year}.nc", b"not data")
    area = directory / "burnable.nc"
    with h5py.File(area, "w") as f:
        f["lat"] = lat
        f["BurableArea"] = burnable_km2
    return archive, area


def _two_years(tmp_path, **kwargs):
    """Cell (row 2, column 2) holds 100 km2 of burnable land where 10 km2
    burn in 2002 and 30 km2 in 2003, 10 of them cropland; its neighbour
    never burns; the rest is sea."""
    burnable = np.zeros((4, 8))
    burnable[2, 2] = 100.0
    burnable[2, 3] = 50.0

    def cell(km2):
        values = np.zeros((4, 8))
        values[2, 2] = km2 * 1e6
        return values

    source = tmp_path / "source"
    source.mkdir()
    return _gfed_files(
        source, {2002: cell(10.0), 2003: cell(30.0)},
        {2002: cell(0.0), 2003: cell(10.0)}, burnable, **kwargs)


def _serve(monkeypatch, archive, area):
    """Downloads answered from the local files; returns the URLs asked."""
    asked = []

    def download(url, md5, destination, on_progress=None):
        asked.append(url)
        destination.write_bytes(
            (archive if "ecosystem" in url else area).read_bytes())
        if on_progress:
            on_progress(100)

    monkeypatch.setattr(ha, "_download_file", download)
    return asked


@pytest.mark.parametrize("north_up", [False, True])
def test_burn_probability_is_the_burned_share_of_the_burnable_land(tmp_path, north_up):
    archive, area = _two_years(tmp_path, north_up=north_up)
    grid, years = ha._burn_probability_grid(archive, area)
    assert years == [2002, 2003]
    assert grid.shape == (4, 8)
    # (10 + 30 - 10 of cropland) km2 over 2 years and 100 km2
    assert grid[2, 2] == pytest.approx(0.15)
    assert grid[2, 3] == 0.0
    assert np.isnan(grid[0, 0])  # no burnable land: no probability, not zero


def test_burn_probability_archive_without_years(tmp_path):
    import zipfile

    _, area = _two_years(tmp_path)
    empty = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty, "w") as z:
        z.writestr("readme.txt", "nothing")
    with pytest.raises(HazardDataError, match="holds no yearly file"):
        ha._burn_probability_grid(empty, area)


def test_wildfire_fetch_reads_the_cell_of_each_location(monkeypatch, tmp_path):
    asked = _serve(monkeypatch, *_two_years(tmp_path))
    cache = tmp_path / "cache"
    f = WildfireFetcher(cache_dir=str(cache))
    events, cb = _progress_collector()
    # (20, -76) is cell (2, 2); (20, -20) its neighbour; (-60, 100) is sea
    hmap = f.fetch([(20.0, -76.0), (20.0, -20.0), (-60.0, 100.0)], [100, 500],
                   on_progress=cb)
    assert (hmap.source, hmap.units, hmap.return_periods) == ("gfed5", "1/yr", [0])
    assert hmap.node_intensities == {0: {0: 0.15}, 1: {0: 0.0}}
    assert hmap.metadata["no_burnable_land_nodes"] == [2]
    assert hmap.metadata["years"] == [2002, 2003]
    assert len(asked) == 2 and events[-1][0] == 100
    # only the grid stays in the cache, not the 305 MB behind it
    assert [p.name for p in cache.rglob("*") if p.is_file()] == [
        f"gfed5_burn_probability_{ha._CACHE_VERSION}.npz"]

    # the next fetch needs no network
    monkeypatch.setattr(ha, "_download_file", _boom)
    again = WildfireFetcher(cache_dir=str(cache)).fetch([(20.0, -76.0)])
    assert again.node_intensities == {0: {0: 0.15}}


def test_wildfire_fetch_download_failure_is_no_data(monkeypatch, tmp_path):
    monkeypatch.setattr(ha, "_download_file", _boom)
    f = WildfireFetcher(cache_dir=str(tmp_path))
    with pytest.raises(HazardDataError, match=(
            r"wildfire \(gfed5\): the burned area record could not be read "
            r"\(OSError: down\)")):
        f.fetch([(20.0, -76.0)])
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


def test_wildfire_fetch_only_sea_is_no_data(monkeypatch, tmp_path):
    _serve(monkeypatch, *_two_years(tmp_path))
    f = WildfireFetcher(cache_dir=str(tmp_path / "cache"))
    with pytest.raises(HazardDataError, match="none of the 1 locations"):
        f.fetch([(-60.0, 100.0)])


class _ChunkedResp(_FakeResp):
    """A download answered in pieces, with its length."""

    def __init__(self, payload: bytes):
        super().__init__(payload)
        self._stream = io.BytesIO(payload)
        self.headers = {"Content-Length": str(len(payload))}

    def read(self, n=-1):
        return self._stream.read(n)


def test_download_file_checks_the_published_checksum(monkeypatch, tmp_path):
    import hashlib

    payload = b"burned area" * 1000
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: _ChunkedResp(payload))
    target = tmp_path / "file.zip"
    seen = []
    ha._download_file("https://example.org/f", hashlib.md5(payload).hexdigest(),
                      target, on_progress=seen.append)
    assert target.read_bytes() == payload and seen[-1] == 100

    other = tmp_path / "other.zip"
    with pytest.raises(ValueError, match="does not match its published checksum"):
        ha._download_file("https://example.org/f", "0" * 32, other)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["file.zip"]


# ===========================================================================
# ScreeningFetcher — full classification path with patched sub-fetchers
# ===========================================================================

def test_screening_classifies_levels(monkeypatch, tmp_path):
    # Patch create_fetcher to return a stub whose .fetch yields high IMs so
    # the classification branches (high/medium/low/very_low) all run.
    class _Stub:
        def __init__(self, haz, im):
            self._haz = haz
            self._im = im

        def fetch(self, coords, rps, **kwargs):
            return HazardIntensityMap(
                hazard_type=self._haz, source="stub",
                intensity_measure="x", units="x",
                return_periods=rps,
                node_intensities={0: {rps[0]: self._im}},
            )

    # Map each hazard to an IM that lands in a different category.
    im_by_haz = {
        "earthquake": 0.5,   # >= high (0.30) -> level 1
        "cyclone": 20.0,     # >= medium (18) -> level 2
        "flood": 0.1,        # >= low (0.05) -> level 3
        "tsunami": 0.0,      # < low -> level 4
        "wildfire": 0.05,    # a burn probability has no level
        "volcanic": 0.5,     # >= low (0.1) -> level 3
        "sea_level_rise": 0.4,  # coastal depth >= medium (0.3) -> level 2
    }

    def _fake_create(haz, source="", **kwargs):
        return _Stub(haz, im_by_haz[haz])

    monkeypatch.setattr(ha, "create_fetcher", _fake_create)
    f = ScreeningFetcher(cache_dir=str(tmp_path))
    events, cb = _progress_collector()
    hmap = f.fetch([(20.0, -76.0)], on_progress=cb, ash_rasters={100: "ash.tif"})
    levels = hmap.node_intensities[0]
    keys = ScreeningFetcher._HAZARD_KEYS
    assert levels[keys["earthquake"]] == 1.0
    assert levels[keys["cyclone"]] == 2.0
    assert levels[keys["flood"]] == 3.0
    assert levels[keys["tsunami"]] == 4.0
    assert levels[keys["volcanic"]] == 3.0
    assert levels[keys["sea_level_rise"]] == 2.0
    assert keys["wildfire"] not in levels
    assert hmap.metadata["raw_im"][0]["wildfire"] == 0.05
    assert hmap.return_periods == ha.DEFAULT_RETURN_PERIODS
    assert events


def test_screening_handles_fetcher_exception(monkeypatch, tmp_path):
    def _fake_create(haz, source="", **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(ha, "create_fetcher", _fake_create)
    f = ScreeningFetcher(cache_dir=str(tmp_path))
    hmap = f.fetch([(20.0, -76.0)])
    # A hazard without data has no level: it is not "very low"
    assert hmap.node_intensities[0] == {}
    # volcanic is screened only with the user's ash rasters
    assert sorted(hmap.metadata["no_data"]) == [
        "cyclone", "earthquake", "flood", "sea_level_rise", "tsunami",
        "wildfire"]
    assert set(hmap.metadata["no_data"].values()) == {"boom"}


# ===========================================================================
# Composite copula fallback + remaining branches
# ===========================================================================

def test_copula_fallback_on_cdf_failure(monkeypatch):
    cra = CompositeRiskAssessment(combination_method="copula")
    import scipy.stats as ss

    # Make multivariate_normal raise so the except-branch runs.
    monkeypatch.setattr(
        ss, "multivariate_normal",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bad cov")),
    )
    out = cra.combine_hazards({"a": 0.2, "b": 0.3})
    # Fallback = independent combination = 1 - (0.8*0.7) = 0.44
    assert out == pytest.approx(0.44, abs=1e-9)


def test_combine_gaussian_copula_empty_and_single():
    cra = CompositeRiskAssessment(combination_method="copula")
    assert cra._combine_gaussian_copula({}) == 0.0
    assert cra._combine_gaussian_copula({"a": 0.4}) == 0.4


def test_compute_risk_coefficients_missing_profile_and_no_probs():
    cra = CompositeRiskAssessment()
    # Profile exists for node 0 but has no failure probs for the component.
    prof = NodeRiskProfile(
        node_index=0, coordinates=(0.0, 0.0),
        hazard_intensities={}, component_failure_probs={"solar_pv": {}},
        composite_risk=0.0, expected_annual_loss=0.0, dominant_hazard="none",
    )
    gen_map = {"g_known": (0, "solar_pv"), "g_missing": (99, "solar_pv")}
    bat_map = {"b_known": (0, "battery"), "b_missing": (99, "battery")}
    gen_c, bat_c = cra.compute_risk_coefficients([prof], gen_map, bat_map)
    # Empty probs and missing profile both yield full coefficient 1.0
    assert gen_c["g_known"] == 1.0
    assert gen_c["g_missing"] == 1.0
    assert bat_c["b_known"] == 1.0
    assert bat_c["b_missing"] == 1.0


def test_compute_risk_coefficients_with_real_probs():
    cra = CompositeRiskAssessment()
    prof = NodeRiskProfile(
        node_index=0, coordinates=(0.0, 0.0),
        hazard_intensities={},
        component_failure_probs={"solar_pv": {"earthquake": 0.9}},
        composite_risk=0.9, expected_annual_loss=0.0, dominant_hazard="earthquake",
        component_annual_unavailability={"solar_pv": {"earthquake": 0.2}},
    )
    gen_c, bat_c = cra.compute_risk_coefficients([prof], {"g": (0, "solar_pv")})
    # The annual unavailability sets the coefficient, not the chance of
    # failing in the extreme event
    assert gen_c["g"] == pytest.approx(0.8, abs=1e-4)
    assert bat_c == {}


def test_risk_coefficient_without_unavailability_is_one():
    """A profile that carries only the extreme event's failure probability
    derates nothing."""
    cra = CompositeRiskAssessment()
    prof = NodeRiskProfile(
        node_index=0, coordinates=(0.0, 0.0),
        hazard_intensities={},
        component_failure_probs={"solar_pv": {"earthquake": 0.9}},
        composite_risk=0.9, expected_annual_loss=0.0, dominant_hazard="earthquake",
    )
    gen_c, _ = cra.compute_risk_coefficients([prof], {"g": (0, "solar_pv")})
    assert gen_c["g"] == 1.0


def test_compute_technology_risk_coefficients_branches():
    cra = CompositeRiskAssessment()
    prof = NodeRiskProfile(
        node_index=1, coordinates=(0.0, 0.0),
        hazard_intensities={},
        component_failure_probs={"battery": {"flood": 0.3}},
        composite_risk=0.3, expected_annual_loss=0.0, dominant_hazard="flood",
        component_annual_unavailability={"battery": {"flood": 0.3}},
    )
    coeffs = cra.compute_technology_risk_coefficients([prof], "battery", n_nodes=3)
    assert len(coeffs) == 3
    assert coeffs[0] == 1.0      # node 0 has no profile
    assert coeffs[1] == pytest.approx(0.7, abs=1e-4)  # node 1 has probs
    assert coeffs[2] == 1.0      # node 2 has no profile


# ===========================================================================
# ScenarioGenerator — build_scenario_tree edge
# ===========================================================================

def test_build_scenario_tree_remaining_clamped_to_one():
    gen = ScenarioGenerator()
    climate = [{"name": f"c{i}", "probability": 0.1} for i in range(5)]
    hazard = [
        {"name": "baseline_no_disaster", "probability": 0.5},
        {"name": "h1", "probability": 0.3},
        {"name": "h2", "probability": 0.2},
    ]
    # max_scenarios < len(climate) forces remaining < 1 -> clamped to 1:
    # only the baseline stays, and with no event kept it is every year.
    red_climate, red_hazard = gen.build_scenario_tree(climate, hazard, max_scenarios=3)
    assert red_climate is climate
    assert [s["name"] for s in red_hazard] == ["baseline_no_disaster"]
    assert red_hazard[0]["probability"] == pytest.approx(1.0, abs=1e-6)


def test_build_scenario_tree_recomputes_the_baseline():
    """The events kept keep their annual probabilities; the baseline is the
    year without any of them, by hazard (RISK-24)."""
    gen = ScenarioGenerator()
    climate = [{"name": "c0", "probability": 1.0}]
    hazard = [
        {"name": "baseline_no_disaster", "probability": 0.6},
        {"name": "h1", "probability": 0.25, "hazard_type": "flood"},
        {"name": "h2", "probability": 0.1, "hazard_type": "cyclone"},
        {"name": "h3", "probability": 0.05, "hazard_type": "flood"},
    ]
    _, red_hazard = gen.build_scenario_tree(climate, hazard, max_scenarios=4)
    assert [s["name"] for s in red_hazard] == ["baseline_no_disaster", "h1", "h2"]
    assert [s["probability"] for s in red_hazard[1:]] == [0.25, 0.1]
    assert red_hazard[0]["probability"] == pytest.approx((1 - 0.25) * (1 - 0.1))
    # the input list is not changed
    assert hazard[0]["probability"] == 0.6
