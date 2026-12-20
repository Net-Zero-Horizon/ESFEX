"""The hazard sources of the Risk & Resilience Workbench, without network.

Every download (``_download_file``) and remote pixel read
(``_read_remote_pixels``) is answered from small files written in the test's
temporary folder, laid out as the real ones.
"""
from __future__ import annotations

import re
import zipfile

import numpy as np
import pytest

from esfex.models import hazard_assessment as ha
from esfex.models.hazard_assessment import (
    CycloneFetcher,
    FloodFetcher,
    HazardDataError,
    ScreeningFetcher,
    SeaLevelFetcher,
    SeismicFetcher,
    TsunamiFetcher,
    VolcanicFetcher,
)


def _raster(path, values, west, north, res, nodata=None, dtype="float32"):
    """A north-up EPSG:4326 GeoTIFF."""
    import rasterio
    from rasterio.transform import from_origin

    values = np.asarray(values, dtype=dtype)
    with rasterio.open(
        path, "w", driver="GTiff", height=values.shape[0], width=values.shape[1],
        count=1, dtype=dtype, crs="EPSG:4326",
        transform=from_origin(west, north, res, res), nodata=nodata,
    ) as ds:
        ds.write(values, 1)
    return path


def _boom(*a, **k):
    raise OSError("down")


def _files(directory):
    return sorted(p.name for p in directory.rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# Return-period curve
# ---------------------------------------------------------------------------

def test_curve_interpolates_log_log():
    out = ha._return_period_curve({20: 30.0, 30: 40.0}, [25])
    t = (np.log(25) - np.log(20)) / (np.log(30) - np.log(20))
    assert out[25] == pytest.approx(np.exp(np.log(30) + t * (np.log(40) - np.log(30))))


def test_curve_between_zero_and_a_value_is_zero():
    assert ha._return_period_curve({20: 0.0, 30: 40.0}, [25]) == {25: 0.0}


def test_curve_leaves_out_periods_outside_without_extrapolation():
    assert ha._return_period_curve({100: 1.0, 500: 2.0}, [10, 100, 1000]) == {100: 1.0}


def test_curve_extrapolates_with_the_end_slopes():
    out = ha._return_period_curve({100: 1.0, 1000: 2.0}, [10, 10000], extrapolate=True)
    assert out[10] == pytest.approx(0.5)
    assert out[10000] == pytest.approx(4.0)


def test_curve_of_one_period_follows_the_law():
    out = ha._return_period_curve({475: 0.3}, [100, 2475], extrapolate=True, law_k=3.0)
    assert out[100] == pytest.approx(0.3 * (100 / 475) ** (1 / 3))
    assert out[2475] == pytest.approx(0.3 * (2475 / 475) ** (1 / 3))


def test_curve_above_a_segment_starting_at_zero_follows_the_law():
    out = ha._return_period_curve({100: 0.0, 475: 0.2}, [10, 1000],
                                  extrapolate=True, law_k=3.0)
    assert out[10] == 0.0
    assert out[1000] == pytest.approx(0.2 * (1000 / 475) ** (1 / 3))


# ---------------------------------------------------------------------------
# Cyclone: STORM
# ---------------------------------------------------------------------------

# 10° cells, 60°S-60°N as STORM; cell (row 3, column 10) holds (25, -75)
def _storm_values(rp):
    values = np.zeros((12, 36), dtype="float32")
    values[3, 10] = {10: 20.0, 20: 30.0, 30: 40.0, 50: 45.0, 100: 50.0,
                     200: 55.0, 300: 58.0, 500: 60.0, 1000: 65.0}[rp]
    values[3, 11] = 0.0 if rp < 100 else 19.0  # calm below the 100-year storm
    return values


def _serve_storm(monkeypatch, tmp_path):
    asked = []

    def download(url, md5, destination, on_progress=None):
        rp = int(re.search(r"constant_(\d+)_YR", url).group(1))
        assert md5 == CycloneFetcher._MD5[rp]
        asked.append(rp)
        _raster(destination, _storm_values(rp), -180.0, 60.0, 10.0, nodata=0.0)

    monkeypatch.setattr(ha, "_download_file", download)
    return asked


def test_cyclone_gust_of_each_return_period(monkeypatch, tmp_path):
    asked = _serve_storm(monkeypatch, tmp_path)
    cache = tmp_path / "cache"
    hmap = CycloneFetcher(cache_dir=cache).fetch(
        [(25.0, -75.0), (25.0, -65.0), (70.0, 0.0)])

    assert hmap.source == "storm" and hmap.units == "m/s"
    assert hmap.return_periods == ha.DEFAULT_RETURN_PERIODS
    g = CycloneFetcher.GUST_FACTOR
    assert g == 1.38
    site = hmap.node_intensities[0]
    assert site[10] == pytest.approx(20.0 * g, abs=0.01)
    assert site[100] == pytest.approx(50.0 * g, abs=0.01)
    # 25 and 250 years between STORM's neighbours, log-log
    assert site[25] == pytest.approx(
        ha._return_period_curve({20: 30.0, 30: 40.0}, [25])[25] * g, abs=0.01)
    assert 55.0 * g < site[250] < 58.0 * g
    # only the periods needed are downloaded
    assert sorted(asked) == [10, 20, 30, 50, 100, 200, 300, 500, 1000]
    # a cell without value, or beyond 60°, is a wind below the stored ones
    assert hmap.node_intensities[1][10] == 0.0 and hmap.node_intensities[1][100] > 0
    assert hmap.metadata["below_storage_threshold"][1] == [10, 25, 50]
    assert hmap.node_intensities[2] == {rp: 0.0 for rp in ha.DEFAULT_RETURN_PERIODS}
    # only small grids stay in the cache, and the next fetch needs no network
    assert all(n.endswith(f"_{ha._CACHE_VERSION}.npz") for n in _files(cache))
    monkeypatch.setattr(ha, "_download_file", _boom)
    again = CycloneFetcher(cache_dir=cache).fetch([(25.0, -75.0)], [100])
    assert again.node_intensities[0][100] == site[100]


def test_cyclone_download_failure_is_no_data(monkeypatch, tmp_path):
    monkeypatch.setattr(ha, "_download_file", _boom)
    with pytest.raises(HazardDataError, match=r"cyclone \(storm\).*OSError: down"):
        CycloneFetcher(cache_dir=tmp_path).fetch([(25.0, -75.0)])
    assert _files(tmp_path) == []


def test_cyclone_return_periods_storm_lacks_entirely(tmp_path):
    with pytest.raises(HazardDataError, match="none of"):
        CycloneFetcher(cache_dir=tmp_path).fetch([(25.0, -75.0)], [5, 20000])


# ---------------------------------------------------------------------------
# Seismic: GEM map and user rasters
# ---------------------------------------------------------------------------

def _serve_gem(monkeypatch, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    values = np.full((3, 36), 1.7976931348623157e308)  # sea
    values[1, 10] = 0.3    # (15, -75)
    values[1, 11] = 0.0    # (15, -65): a land cell of no hazard
    tif = _raster(source / SeismicFetcher._RASTER, values, -180.0, 30.0, 10.0,
                  nodata=1.7976931348623157e308, dtype="float64")
    archive = source / "gem.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(tif, SeismicFetcher._RASTER)
    asked = []

    def download(url, md5, destination, on_progress=None):
        assert md5 == "aa62c4c9d940637afac8cfe934b64742"
        asked.append(url)
        destination.write_bytes(archive.read_bytes())

    monkeypatch.setattr(ha, "_download_file", download)
    return asked


def test_gem_map_needs_the_licence_before_the_download(monkeypatch, tmp_path):
    asked = _serve_gem(monkeypatch, tmp_path)
    f = SeismicFetcher(cache_dir=tmp_path / "cache")
    assert f.licence_needed()
    with pytest.raises(HazardDataError, match="CC BY-NC-SA 4.0"):
        f.fetch([(15.0, -75.0)])
    assert asked == []


def test_gem_pga_scaled_by_eurocode_8(monkeypatch, tmp_path):
    asked = _serve_gem(monkeypatch, tmp_path)
    cache = tmp_path / "cache"
    hmap = SeismicFetcher(cache_dir=cache).fetch(
        [(15.0, -75.0), (15.0, -65.0), (15.0, 0.0)], accept_licence=True)

    assert hmap.source == "gem" and hmap.units == "g"
    assert hmap.return_periods == sorted(ha.DEFAULT_RETURN_PERIODS + [475])
    site = hmap.node_intensities[0]
    assert site[475] == pytest.approx(0.3)
    assert site[100] == pytest.approx(0.3 * (100 / 475) ** (1 / 3), abs=1e-4)
    assert hmap.node_intensities[1][1000] == 0.0          # a real zero
    assert hmap.metadata["no_coverage_nodes"] == [2]      # sea: no data
    assert 2 not in hmap.node_intensities
    assert hmap.metadata["licence"] == "CC BY-NC-SA 4.0"
    assert len(asked) == 1
    assert _files(cache) == [f"gem_pga475_{ha._CACHE_VERSION}.npz"]

    # once in the cache, no licence question and no network
    monkeypatch.setattr(ha, "_download_file", _boom)
    f = SeismicFetcher(cache_dir=cache)
    assert not f.licence_needed()
    assert f.fetch([(15.0, -75.0)], [475]).node_intensities[0][475] == pytest.approx(0.3)


def test_seismic_user_rasters(tmp_path):
    one = _raster(tmp_path / "pga475.tif", [[0.2, np.nan]], -80.0, 20.0, 5.0,
                  nodata=np.nan)
    f = SeismicFetcher(cache_dir=tmp_path, source="user_raster")
    hmap = f.fetch([(17.0, -78.0), (17.0, -73.0)], [100, 1000],
                   pga_rasters={475: str(one)})
    assert hmap.source == "user_raster"
    assert hmap.node_intensities[0][475] == pytest.approx(0.2)
    assert hmap.node_intensities[0][100] == pytest.approx(0.2 * (100 / 475) ** (1 / 3), abs=1e-4)
    assert hmap.metadata["no_coverage_nodes"] == [1]

    two = _raster(tmp_path / "pga2475.tif", [[0.4, 0.1]], -80.0, 20.0, 5.0)
    hmap = f.fetch([(17.0, -78.0)], [1000, 10000],
                   pga_rasters={475: str(one), 2475: str(two)})
    site = hmap.node_intensities[0]
    assert 0.2 < site[1000] < 0.4
    slope = np.log(0.4 / 0.2) / np.log(2475 / 475)
    assert site[10000] == pytest.approx(0.4 * (10000 / 2475) ** slope, abs=1e-4)

    with pytest.raises(HazardDataError, match="no raster given"):
        f.fetch([(17.0, -78.0)])


def test_volcanic_only_from_the_users_rasters(tmp_path):
    f = VolcanicFetcher(cache_dir=tmp_path)
    with pytest.raises(HazardDataError, match="not assessed"):
        f.fetch([(17.0, -78.0)])
    low = _raster(tmp_path / "ash100.tif", [[1.0]], -80.0, 20.0, 5.0)
    high = _raster(tmp_path / "ash1000.tif", [[10.0]], -80.0, 20.0, 5.0)
    hmap = f.fetch([(17.0, -78.0)], [10, 250, 5000],
                   ash_rasters={100: str(low), 1000: str(high)})
    # interpolated between the rasters, nothing outside them
    assert sorted(hmap.node_intensities[0]) == [100, 250, 1000]
    assert hmap.node_intensities[0][250] == pytest.approx(10 ** np.log10(2.5), abs=1e-3)
    assert hmap.units == "mm"


# ---------------------------------------------------------------------------
# Flood and coastal flooding: Aqueduct Floods
# ---------------------------------------------------------------------------

def _serve_aqueduct(monkeypatch, depth_of):
    """Remote reads answered by ``depth_of(file name, (lat, lon))``."""
    read = []

    def pixels(url, coords):
        name = url.rsplit("/", 1)[-1]
        read.append(name)
        return [depth_of(name, c) for c in coords]

    monkeypatch.setattr(ha, "_read_remote_pixels", pixels)
    return read


def _rp_of(name):
    return int(re.search(r"_rp0*(\d+)", name).group(1))


def test_river_flood_historical_baseline(monkeypatch, tmp_path):
    def depth(name, c):
        if c[0] > 50:
            return None                 # sea: outside the maps
        if c[0] > 40:
            return 0.0                  # dry land
        return _rp_of(name) / 100.0

    read = _serve_aqueduct(monkeypatch, depth)
    coords = [(10.0, 100.0), (45.0, 10.0), (55.0, 0.0)]
    hmap = FloodFetcher(cache_dir=tmp_path).fetch(coords)

    assert all(n.startswith("inunriver_historical_000000000WATCH_1980_rp") for n in read)
    assert "inunriver_historical_000000000WATCH_1980_rp00025.tif" in read
    assert hmap.return_periods == ha.DEFAULT_RETURN_PERIODS
    assert hmap.node_intensities[0][250] == 2.5
    assert hmap.node_intensities[1] == {rp: 0.0 for rp in ha.DEFAULT_RETURN_PERIODS}
    assert hmap.metadata["dry_nodes"] == [1]
    assert hmap.metadata["no_coverage_nodes"] == [2]
    assert 2 not in hmap.node_intensities

    # every answer is cached: the next fetch reads nothing
    read.clear()
    again = FloodFetcher(cache_dir=tmp_path).fetch(coords)
    assert read == [] and again.node_intensities == hmap.node_intensities
    assert again.metadata["no_coverage_nodes"] == [2]


def test_river_flood_future_is_the_mean_of_the_five_gcms(monkeypatch, tmp_path):
    read = _serve_aqueduct(
        monkeypatch, lambda name, c: float(FloodFetcher.GCMS.index(
            name.split("_")[2])))
    hmap = FloodFetcher(cache_dir=tmp_path).fetch(
        [(10.0, 100.0)], [100], ssp="SSP3-7.0", year=2060)
    assert sorted(read) == sorted(
        f"inunriver_rcp8p5_{g}_2050_rp00100.tif" for g in FloodFetcher.GCMS)
    assert hmap.node_intensities[0][100] == 2.0   # mean of 0..4
    assert hmap.metadata["scenario"] == "rcp8p5" and hmap.metadata["year"] == "2050"


def test_a_failed_read_is_not_data_and_is_asked_again(monkeypatch, tmp_path):
    monkeypatch.setattr(ha, "_read_remote_pixels", _boom)
    with pytest.raises(HazardDataError, match=r"flood \(aqueduct\).*OSError: down"):
        FloodFetcher(cache_dir=tmp_path).fetch([(10.0, 100.0)], [100])
    assert _files(tmp_path) == []
    read = _serve_aqueduct(monkeypatch, lambda name, c: 1.0)
    hmap = FloodFetcher(cache_dir=tmp_path).fetch([(10.0, 100.0)], [100])
    assert read and hmap.node_intensities[0][100] == 1.0


def test_coastal_flooding_files_of_the_scenario(monkeypatch, tmp_path):
    read = _serve_aqueduct(monkeypatch, lambda name, c: 0.5)
    f = SeaLevelFetcher(cache_dir=tmp_path)
    hmap = f.fetch([(10.0, 100.0)], [10, 100])
    assert sorted(read) == ["inuncoast_historical_nosub_hist_rp0010_0.tif",
                            "inuncoast_historical_nosub_hist_rp0100_0.tif"]
    assert hmap.hazard_type == "sea_level_rise"
    assert hmap.intensity_measure == "coastal inundation depth"
    assert hmap.return_periods == [10, 100]

    read.clear()
    f.fetch([(10.0, 100.0)], [100], ssp="SSP2-4.5", year=2045)
    assert read == ["inuncoast_rcp4p5_nosub_2050_rp0100_0_perc_50.tif"]
    read.clear()
    f.fetch([(10.0, 100.0)], [100], ssp="ssp585", year=2090,
            slr_percentile=95, subsidence=True)
    assert read == ["inuncoast_rcp8p5_wtsub_2080_rp0100_0.tif"]
    with pytest.raises(HazardDataError, match="percentiles"):
        f.fetch([(10.0, 100.0)], [100], ssp="ssp585", slr_percentile=90)
    with pytest.raises(HazardDataError, match="unknown climate scenario"):
        f.fetch([(10.0, 100.0)], [100], ssp="RCP2.6")


# ---------------------------------------------------------------------------
# Tsunami: Global Tsunami Model
# ---------------------------------------------------------------------------

_PTHA_HEADER = (
    "FID;rate_5;rate_10;rate_25;rate_50;rate_100;rate_300;rate_500;rate_1000;"
    "rate_2000;ari10;ari50;ari100;ari200;ari500;ari1000;ari2500;ari500P;"
    "ari500M;ari500LL;ari500ZL;POINT_X;POINT_Y\n")


def _serve_tsunami(monkeypatch, tmp_path):
    import geopandas as gpd
    from shapely.geometry import LineString

    source = tmp_path / "source"
    source.mkdir()
    rates = ";".join(["0.1"] * 9)
    rows = [
        # a point off the coast at 0°E, and one at 200°E (-160°)
        f"0;{rates};0.1;0.5;1.0;2.0;4.0;6.0;9.0;1;1;1;1;1.0;-0.2\n",
        f"1;{rates};0.1;0.1;0.1;0.2;0.3;0.4;0.5;1;1;1;1;200.0;10.0\n",
    ]
    (source / "globalPTHA.txt").write_text(_PTHA_HEADER + "".join(rows))
    # the coastline: the equator from 0°E to 2°E
    gpd.GeoDataFrame(geometry=[LineString([(0.0, 0.0), (2.0, 0.0)])],
                     crs="EPSG:4326").to_file(source / "ne_10m_coastline.shp")

    def download(url, md5, destination, on_progress=None):
        destination.write_bytes((source / destination.name).read_bytes())

    monkeypatch.setattr(ha, "_download_file", download)


def test_tsunami_runup_of_the_nearest_point_within_the_inland_reach(monkeypatch, tmp_path):
    _serve_tsunami(monkeypatch, tmp_path)
    cache = tmp_path / "cache"
    # 5.5 km and 22 km inland of the coastline; a site near the -160° point
    hmap = TsunamiFetcher(cache_dir=cache).fetch(
        [(0.05, 0.5), (0.2, 0.5), (10.0, -160.05)], [100])

    assert hmap.return_periods == [10, 50, 100, 200, 500, 1000, 2500]
    assert hmap.node_intensities[0] == {10: 0.1, 50: 0.5, 100: 1.0, 200: 2.0,
                                        500: 4.0, 1000: 6.0, 2500: 9.0}
    assert hmap.metadata["coast_km"][0] == pytest.approx(5.53, abs=0.05)
    assert hmap.metadata["nearest_point_km"][0] == pytest.approx(62.2, abs=1.0)
    # farther than 10 km from the coast: a real zero, listed
    assert hmap.node_intensities[1] == {rp: 0.0 for rp in hmap.return_periods}
    assert hmap.metadata["beyond_inland_reach_nodes"] == [1, 2]
    assert hmap.metadata["coast_km"][1] is None
    assert hmap.metadata["nearest_point_km"][2] < 10.0
    assert sorted(_files(cache)) == sorted([
        f"gtm_ptha_{ha._CACHE_VERSION}.npz",
        f"ne_10m_coastline_{ha._CACHE_VERSION}.npz"])

    monkeypatch.setattr(ha, "_download_file", _boom)
    again = TsunamiFetcher(cache_dir=cache).fetch([(0.05, 0.5)])
    assert again.node_intensities[0][100] == 1.0


# ---------------------------------------------------------------------------
# Screening and cache
# ---------------------------------------------------------------------------

def test_screening_passes_the_sources_choices(monkeypatch, tmp_path):
    made = []

    class _Stub:
        def __init__(self, hazard):
            self.hazard = hazard

        def fetch(self, coords, rps, **kwargs):
            made.append((self.hazard, kwargs))
            return ha.HazardIntensityMap(self.hazard, "stub", "x", "x", rps,
                                         {0: {rps[0]: 0.0}})

    sources = {}

    def create(hazard, source="", **kwargs):
        sources[hazard] = (source, kwargs.get("cache_dir"))
        return _Stub(hazard)

    monkeypatch.setattr(ha, "create_fetcher", create)
    ScreeningFetcher(cache_dir=tmp_path).fetch(
        [(0.0, 0.0)], accept_licence=True, pga_rasters={475: "pga.tif"})
    assert sources["earthquake"] == ("user_raster", tmp_path)
    assert "volcanic" not in sources
    assert all(kw.get("accept_licence") for _, kw in made)


def test_cache_files_of_earlier_versions_are_not_read(tmp_path):
    f = FloodFetcher(cache_dir=tmp_path)
    path = f._cache_path("key")
    assert f"_{ha._CACHE_VERSION}_" in path.name and ha._CACHE_VERSION == "v3"
    path.with_name(path.name.replace("_v3_", "_v2_")).write_text('{"100": 0.0}')
    assert f._load_cache("key") is None
